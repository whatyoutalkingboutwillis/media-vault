"""FastAPI server: JSON API + the local GUI. Bound to 127.0.0.1 by default."""

from __future__ import annotations

import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, db, engine, maintenance, security, subscriptions
from .worker import RUNNER

WEB_DIR = Path(__file__).parent / "web"
URL_RE = re.compile(r"^https?://\S+$", re.I)

app = FastAPI(title="Media Vault", version=__version__, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")

_update_state: dict = {"running": False, "message": "", "detail": "", "channel": ""}
_sched_stop = threading.Event()


@app.middleware("http")
async def guard(request, call_next):
    """Host allowlist + optional token + security headers. See app/security.py."""
    response = None
    if not security.host_allowed(request.headers.get("host", "")):
        response = JSONResponse({"detail": "host not allowed"}, status_code=403)

    if response is None:
        length = request.headers.get("content-length")
        if length:
            try:
                if int(length) > security.MAX_BODY_BYTES:
                    response = JSONResponse({"detail": "payload too large"}, status_code=413)
            except ValueError:
                response = JSONResponse({"detail": "bad content-length"}, status_code=400)

    if response is None and not security.token_ok(request):
        response = JSONResponse(
            {"detail": "authentication required", "hint": "open the URL printed by the launcher"},
            status_code=401,
        )

    if response is None:
        response = await call_next(request)

    # applied to every response, including refusals
    for key, value in security.security_headers().items():
        response.headers.setdefault(key, value)

    # Never let a stale bundle hide a fix: the UI is served from disk and changes often.
    if request.url.path.startswith("/static/"):
        response.headers["cache-control"] = "no-cache, must-revalidate"

    if response.status_code < 400 and security.CFG.enabled and request.query_params.get("token"):
        response.set_cookie(
            security.COOKIE_NAME,
            security.CFG.token or "",
            max_age=security.cookie_max_age(),
            httponly=True,
            samesite="strict",
            path="/",
        )
    return response



def _subscription_loop() -> None:
    """Run due subscriptions while the GUI is open. The systemd timer covers the rest."""
    _sched_stop.wait(8)
    while not _sched_stop.is_set():
        try:
            settings = db.load_settings()
            if settings.get("subscriptions_enabled", True):
                for summary in subscriptions.run_due(wait=False):
                    if summary.get("created"):
                        db.add_event(
                            None,
                            "info",
                            f"subscription {summary['id']} queued {summary['created']} new item(s)",
                        )
        except Exception as exc:  # never let the scheduler die
            db.add_event(None, "error", f"subscription scheduler: {exc}")
        _sched_stop.wait(60)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    db.init_db()
    db.connect()
    RUNNER.start()
    _sched_stop.clear()
    threading.Thread(target=_subscription_loop, name="subscription-scheduler", daemon=True).start()
    threading.Thread(target=_startup_prune, name="startup-prune", daemon=True).start()
    db.add_event(None, "info", f"app started (v{__version__}, engine {engine.engine_version()})")
    try:
        yield
    finally:
        _sched_stop.set()
        RUNNER.stop()


def _startup_prune() -> None:
    """Abandoned partial downloads are pure waste after a week."""
    try:
        settings = db.load_settings()
        result = maintenance.prune_incomplete(
            str(settings.get("download_dir") or ""), maintenance.DEFAULT_RETENTION_DAYS
        )
        if result["removed"]:
            db.add_event(
                None,
                "info",
                f"pruned {result['removed']} stale partial file(s), freed "
                f"{result['freed'] / 1048576:.0f} MiB",
            )
        dropped = db.prune_events(days=30.0)
        if dropped:
            db.add_event(None, "info", f"pruned {dropped} log line(s) older than 30 days")
    except Exception:
        pass


app.router.lifespan_context = lifespan



# ------------------------------------------------------------------ pages
@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


@app.get("/favicon.ico")
def favicon() -> FileResponse:
    icon = WEB_DIR / "favicon.svg"
    if icon.exists():
        return FileResponse(icon, media_type="image/svg+xml")
    raise HTTPException(404)


# ------------------------------------------------------------------ state
@app.get("/api/library")
def library(
    q: str = "",
    kind: str = "",
    sort: str = "newest",
    limit: int = 60,
    offset: int = 0,
) -> dict:
    """Paged library read — the queue poll must not carry hundreds of rows."""
    items, total = db.query_items(q=q, kind=kind, sort=sort, limit=limit, offset=offset)
    return {
        "items": items,
        "total": total,
        "limit": max(1, min(int(limit or 60), 500)),
        "offset": max(0, int(offset or 0)),
        "query": q,
        "kind": kind,
        "sort": sort,
    }


@app.get("/api/jobs")
def get_jobs(status: str = "finished", limit: int = 60, offset: int = 0) -> dict:
    jobs, total = db.query_jobs(status=status, limit=limit, offset=offset)
    return {"jobs": jobs, "total": total, "status": status, "limit": limit, "offset": offset}


@app.get("/api/state")
def state() -> JSONResponse:
    settings = db.load_settings()
    # Only the active queue rides along with the 1-second poll; finished jobs are paged
    # separately, or a long-lived install ships ~200 KB of history every second.
    active_jobs, _ = db.query_jobs("active", limit=200)
    payload = {
        "version": __version__,
        "health": _health_payload(),
        "settings": settings,
        "jobs": active_jobs,
        "subscriptions": subscriptions.list_subs(),
        "stats": db.stats(),
        "runner": {"running": RUNNER.running_count()},
        "engine_update": _update_state,
        "now": time.time(),
    }
    return JSONResponse(payload)


@app.post("/api/maintenance/prune")
def prune(payload: dict = Body(default={})) -> dict:
    settings = db.load_settings()
    days = payload.get("days", maintenance.DEFAULT_RETENTION_DAYS)
    result = maintenance.prune_incomplete(str(settings.get("download_dir") or ""), float(days))
    db.add_event(
        None,
        "info",
        f"pruned {result['removed']} partial file(s), freed {result['freed'] / 1048576:.0f} MiB",
    )
    return {"ok": True, **result}


@app.post("/api/maintenance/adopt")
def adopt(payload: dict = Body(default={})) -> dict:
    """Register files on disk that the library doesn't know about (playlist/leftover downloads)."""
    settings = db.load_settings()
    result = maintenance.adopt_orphans(
        str(settings.get("download_dir") or ""), dry_run=bool(payload.get("dry_run"))
    )
    db.add_event(
        None,
        "info",
        f"adopted {result['adopted']} file(s) from disk; freed "
        f"{result['freed'] / 1048576:.0f} MiB of temp duplicates",
    )
    return {"ok": True, **result}


@app.get("/api/health")
def health() -> dict:
    return _health_payload()


LOW_DISK_BYTES = 10 * 2 ** 30  # shout before it is a problem, not after


def _health_payload() -> dict:
    payload = engine.health()
    try:
        # Free space where downloads actually land — not necessarily the home filesystem.
        settings = db.load_settings()
        target = Path(os.path.expanduser(str(settings.get("download_dir") or Path.home())))
        while not target.exists() and target != target.parent:
            target = target.parent
        usage = shutil.disk_usage(str(target))
        payload["disk_free"] = usage.free
        payload["disk_total"] = usage.total
        # warn either in absolute terms or when the filesystem is nearly full (big media files)
        payload["disk_low"] = usage.free < LOW_DISK_BYTES or usage.free < usage.total * 0.05
    except OSError:
        payload["disk_free"] = None
        payload["disk_low"] = False
    return payload


@app.get("/api/access")
def access(request: Request) -> dict:
    """LAN URLs (token included) so the app can be used from a phone/tablet."""
    port = request.url.port or 8765
    urls = security.access_urls(port)
    return {
        "enabled": bool(urls),
        "bound_to": security.CFG.host,
        "urls": urls,
        "token_enabled": bool(security.CFG.enabled),
        "lan_ips": security.lan_addresses(),
    }


@app.get("/api/events")
def events(limit: int = 200) -> dict:
    return {"events": db.recent_events(limit=min(1000, max(1, limit)))}


@app.post("/api/restart")
def restart(payload: dict = Body(default={})) -> dict:
    """Relaunch this process (used after an engine update). Same port, detached child."""
    import subprocess
    import sys
    import threading

    port = int(payload.get("port") or 8765)
    host = os.environ.get("MEDIA_VAULT_BIND_HOST") or security.CFG.host or "127.0.0.1"
    root = str(Path(__file__).resolve().parent.parent)
    token = security.CFG.token or ""

    def go() -> None:
        time.sleep(0.4)
        env = dict(os.environ)
        env["PYTHONPATH"] = root + os.pathsep + env.get("PYTHONPATH", "")
        try:
            proc = subprocess.Popen(
                [sys.executable, "-m", "app", "--host", host, "--port", str(port),
                 "--no-browser", "--wait-port", *(["--token", token] if token else [])],
                cwd=root,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception:
            return  # stay alive: a failed relaunch must not take the app down
        time.sleep(1.2)
        if proc.poll() is None:  # child is alive → it is safe to hand over
            os._exit(0)

    thread = threading.Thread(target=go, name="restart", daemon=True)
    thread.start()
    return {"ok": True, "port": port}


@app.get("/api/jobs/{job_id}/log")
def job_log(job_id: int, limit: int = 150) -> dict:
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return {"job": job, "events": db.job_events(job_id, limit=limit)}


# ------------------------------------------------------------------ jobs
QUALITY_VALUES = {"best"} | {str(h) for h in (4320, 2160, 1440, 1080, 720, 480, 360, 240, 144)}
ACTIVE_STATUSES = "('queued','running','processing','retry_wait','needs_auth')"


def _clean_urls(raw) -> list[str]:
    if isinstance(raw, str):
        candidates = re.split(r"[\s,]+", raw)
    elif isinstance(raw, list):
        candidates = [str(x) for x in raw]
    else:
        candidates = []
    seen, out = set(), []
    for cand in candidates:
        cand = cand.strip().strip("'\"")
        if not cand or cand in seen:
            continue
        if not URL_RE.match(cand):
            raise HTTPException(400, f"not an http(s) URL: {cand[:120]}")
        if len(cand) > 2000:
            raise HTTPException(400, "URL too long")
        seen.add(cand)
        out.append(cand)
    if not out:
        raise HTTPException(400, "no URLs given")
    return out


def _clean_quality(raw, fallback: str = "1080") -> str:
    value = str(raw or fallback).strip().lower()
    if value in QUALITY_VALUES:
        return value
    if value.isdigit() and 144 <= int(value) <= 4320:
        return value
    raise HTTPException(400, f"unsupported quality: {value[:20]!r} (use best or 144-4320)")


def _safe_download_dir(raw) -> str:
    path = os.path.abspath(os.path.expanduser(str(raw)))
    home = os.path.abspath(os.path.expanduser("~"))
    if not (path == home or path.startswith(home + os.sep)):
        raise HTTPException(400, "download_dir must be inside your home directory")
    return path


def _already_queued(url: str) -> bool:
    row = db.connect().execute(
        f"SELECT 1 FROM jobs WHERE url=? AND status IN {ACTIVE_STATUSES} LIMIT 1", (url,)
    ).fetchone()
    return row is not None


_VIDEO_ID_RE = re.compile(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})")


def _video_id_from_url(url: str) -> str | None:
    match = _VIDEO_ID_RE.search(url or "")
    return match.group(1) if match else None


def _already_downloaded(video_id: str | None, kind: str) -> bool:
    """True only when the library row exists *and* its file is still on disk."""
    if not video_id:
        return False
    item = db.get_item(f"{video_id}:{kind}")
    path = item.get("path") if item else None
    return bool(path) and os.path.exists(str(path))


@app.post("/api/jobs")
def add_jobs(payload: dict = Body(...)) -> dict:
    settings = db.load_settings()
    urls = _clean_urls(payload.get("url") or payload.get("urls"))
    kind = payload.get("kind") or settings["default_kind"]
    if kind not in ("video", "audio"):
        raise HTTPException(400, "kind must be video or audio")
    quality = _clean_quality(payload.get("quality"), str(settings.get("video_quality") or "1080"))
    playlist = bool(payload.get("playlist", settings.get("playlist")))
    job_options = {}
    if payload.get("embed_thumbnail") is not None:
        job_options["embed_thumbnail"] = bool(payload["embed_thumbnail"])
    if payload.get("embed_metadata") is not None:
        job_options["embed_metadata"] = bool(payload["embed_metadata"])
    if payload.get("sponsorblock") is not None:
        job_options["sponsorblock"] = bool(payload["sponsorblock"])
    if payload.get("format_override"):
        job_options["format"] = str(payload["format_override"])[:200]
    if payload.get("audio_format"):
        job_options["audio_format"] = str(payload["audio_format"])[:10]
    if payload.get("download_dir"):
        job_options["download_dir"] = _safe_download_dir(payload["download_dir"])

    created, errors, skipped = [], [], []
    for url in urls:
        targets: list[dict] = []
        if playlist:
            try:
                targets = engine.expand_playlist(url, settings)
            except Exception as exc:  # surface, don't swallow
                errors.append({"url": url, "error": str(exc)[:300]})
                continue
        else:
            targets = [{"url": url}]

        for entry in targets:
            target_url = entry.get("url")
            if not target_url:
                continue
            if _already_queued(target_url):
                skipped.append({"url": target_url, "reason": "already in the queue"})
                continue
            vid = entry.get("video_id") or _video_id_from_url(target_url)
            if _already_downloaded(vid, kind):
                skipped.append({"url": target_url, "reason": "already in the library"})
                continue
            job_id = db.create_job(
                url=target_url,
                kind=kind,
                quality=quality,
                max_attempts=int(settings.get("max_attempts") or 4),
                playlist_title=entry.get("playlist_title"),
                playlist_index=entry.get("playlist_index"),
                options=job_options,
            )
            created.append({"id": job_id, "url": target_url, "title": entry.get("title")})
            db.add_event(job_id, "info", f"queued ({kind}/{quality})")
    return {"created": created, "errors": errors, "skipped": skipped}


@app.post("/api/jobs/retry-failed")
def retry_failed() -> dict:
    rows = db.connect().execute(
        "SELECT id FROM jobs WHERE status IN ('failed','needs_auth','cancelled')"
    ).fetchall()
    for row in rows:
        RUNNER.retry(row["id"])
    return {"ok": True, "retried": len(rows)}


@app.post("/api/jobs/clear-finished")
def clear_finished() -> dict:
    conn = db.connect()
    with conn:
        cur = conn.execute("DELETE FROM jobs WHERE status IN ('done','cancelled')")
    db.add_event(None, "info", f"cleared {cur.rowcount} finished job(s) from the queue")
    return {"ok": True, "removed": cur.rowcount}


@app.post("/api/jobs/{job_id}/cancel")
def cancel_job(job_id: int) -> dict:
    if not RUNNER.cancel(job_id):
        raise HTTPException(409, "job cannot be cancelled")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry")
def retry_job(job_id: int) -> dict:
    if not RUNNER.retry(job_id):
        raise HTTPException(404, "job not found")
    return {"ok": True}


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: int) -> dict:
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    if job["status"] in ("running", "processing"):
        RUNNER.cancel(job_id)
    conn = db.connect()
    with conn:
        conn.execute("DELETE FROM jobs WHERE id=?", (job_id,))
    db.add_event(None, "info", f"job {job_id} removed from queue (library record kept)")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/open")
def open_job(job_id: int) -> dict:
    job = db.get_job(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    target = job.get("output_path")
    if not target:
        raise HTTPException(409, "job has no output file")
    return _reveal(target)


@app.post("/api/jobs/{job_id}/play")
def play_job(job_id: int) -> dict:
    job = db.get_job(job_id)
    if not job or not job.get("output_path"):
        raise HTTPException(409, "job has no output file")
    return _play_file(job["output_path"])


def _graphical_session() -> tuple[bool, str]:
    """Can this process actually open a window?"""
    if os.environ.get("WAYLAND_DISPLAY") or os.environ.get("DISPLAY"):
        return True, ""
    runtime = os.environ.get("XDG_RUNTIME_DIR") or ""
    if runtime and os.path.exists(os.path.join(runtime, "wayland-0")):
        return False, (
            "the app was started outside your desktop session (no DISPLAY/WAYLAND_DISPLAY). "
            "Launch Media Vault from your desktop (menu entry or a terminal in your session), "
            "or use Preview to play it in the browser."
        )
    return False, (
        "no desktop session is available to this process, so it cannot open a media player"
    )


PLAYABLE_EXTS = {
    ".mkv", ".mp4", ".webm", ".mov", ".avi", ".m4v",
    ".mp3", ".m4a", ".opus", ".wav", ".flac", ".ogg",
}


def _launch(cmd: list[str], grace: float = 4.0) -> tuple[bool, str]:
    """Run an opener and report whether it actually accepted the file.

    Output goes to temp files, not pipes: a long-running player would otherwise block once the
    pipe buffer filled. Processes that outlive `grace` are reaped by a thread so they cannot
    linger as zombies under the service.
    """
    import tempfile

    out = tempfile.TemporaryFile()
    err = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(cmd, stdout=out, stderr=err, start_new_session=True)
    except OSError as exc:
        out.close()
        err.close()
        return False, str(exc)
    try:
        code = proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        threading.Thread(target=proc.wait, daemon=True).start()
        # the files stay open for the life of the player; detach our handles
        return True, ""
    detail = ""
    if code != 0:
        err.seek(0)
        detail = err.read().decode("utf-8", "replace").strip()
    out.close()
    err.close()
    if code == 0:
        return True, ""
    return False, detail[-400:].replace("\n", " ")


def _play_file(path: str) -> dict:
    """Open a media file with a real player.

    `xdg-open` returns 0 whether or not anything appears (wrong MIME handler, no handler,
    or a file manager that silently ignores it), so playing goes straight to mpv when it is
    installed and only falls back to the desktop opener otherwise.
    """
    if not os.path.exists(path):
        raise HTTPException(404, f"missing on disk: {path}")

    graphical, hint = _graphical_session()
    if not graphical:
        raise HTTPException(409, f"cannot open: {hint}")

    ext = os.path.splitext(path)[1].lower()
    mpv = shutil.which("mpv")
    if mpv and ext in PLAYABLE_EXTS:
        ok, detail = _launch([mpv, "--player-operation-mode=pseudo-gui", "--", path], grace=1.5)
        if ok:
            return {"ok": True, "player": "mpv", "path": path}
        attempts = [f"mpv: {detail or 'failed'}"]
    else:
        attempts = []

    for name in (["xdg-open"], ["gio", "open"]):
        exe = shutil.which(name[0])
        if not exe:
            continue
        ok, detail = _launch([exe, *name[1:], path], grace=1.5)
        if ok:
            return {"ok": True, "player": name[0], "path": path}
        attempts.append(f"{name[0]}: {detail or 'failed'}")

    raise HTTPException(500, "could not open a player: " + (" | ".join(attempts) or "none available"))


def _reveal(path: str, open_file: bool = False) -> dict:
    if not os.path.exists(path):
        raise HTTPException(404, f"missing on disk: {path}")
    folder = path if os.path.isdir(path) else os.path.dirname(path) or "."
    target = path if open_file else folder

    graphical, hint = _graphical_session()
    if not graphical:
        raise HTTPException(409, f"cannot open: {hint}")

    attempts: list[str] = []
    for name in (["xdg-open"], ["gio", "open"]):
        exe = shutil.which(name[0])
        if not exe:
            continue
        ok, detail = _launch([exe, *name[1:], target])
        if ok:
            return {"ok": True, "folder": folder}
        attempts.append(f"{name[0]}: {detail or 'failed'}")
    raise HTTPException(500, "could not open: " + (" | ".join(attempts) or "no opener available"))


def _range_bounds(header: str, size: int) -> tuple[int, int, int]:
    """Parse a Range header. Returns (start, end, status). Raises ValueError when unsatisfiable."""
    if not header:
        return 0, size - 1, 200
    match = re.match(r"^bytes=(\d*)-(\d*)$", header.strip())
    if not match:
        raise ValueError("malformed range")
    first, last = match.group(1), match.group(2)
    if not first and not last:
        raise ValueError("empty range")
    if first:
        start = int(first)
        end = int(last) if last else size - 1
    else:  # suffix form: bytes=-N (last N bytes)
        start = max(0, size - int(last))
        end = size - 1
    if start >= size or start > end:
        raise ValueError("unsatisfiable range")
    return start, min(end, size - 1), 206



# ------------------------------------------------------------------ inspect
@app.post("/api/probe")
def probe(payload: dict = Body(...)) -> dict:
    settings = db.load_settings()
    urls = _clean_urls(payload.get("url"))
    out = []
    for url in urls[:3]:
        try:
            out.append({"url": url, "ok": True, "data": engine.probe(url, settings)})
        except Exception as exc:
            from .classify import classify

            cls = classify(str(exc))
            out.append(
                {
                    "url": url,
                    "ok": False,
                    "error": str(exc)[:500],
                    "error_class": cls.error_class,
                    "hint": cls.hint,
                }
            )
    return {"results": out, "health": engine.health()}


# ------------------------------------------------------------------ settings
@app.post("/api/settings")
def update_settings(payload: dict = Body(...)) -> dict:
    unknown = set(payload) - set(db.DEFAULTS)
    if unknown:
        raise HTTPException(400, f"unknown settings: {sorted(unknown)}")
    try:
        saved = db.save_settings(payload)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    db.add_event(None, "info", f"settings updated: {', '.join(sorted(payload))}")
    return {"settings": saved}


# ------------------------------------------------------------------ library
@app.post("/api/items/{item_key}/open")
def open_item(item_key: str) -> dict:
    item = db.get_item(item_key)
    if not item:
        raise HTTPException(404, "item not found")
    return _reveal(item["path"] or "")


@app.post("/api/items/{item_key}/play")
def play_item(item_key: str) -> dict:
    item = db.get_item(item_key)
    if not item or not item.get("path"):
        raise HTTPException(404, "item not found")
    return _play_file(item["path"])


@app.get("/api/media/{item_key}")
def media(item_key: str, request: Request):
    """Stream a library file to the browser with Range support (seeking works)."""
    item = db.get_item(item_key)
    if not item or not item.get("path") or not os.path.isfile(item["path"]):
        raise HTTPException(404, "file not found")
    path = item["path"]
    size = os.path.getsize(path)
    if size <= 0:
        raise HTTPException(409, "file is empty")

    try:
        start, end, status = _range_bounds(request.headers.get("range", ""), size)
    except ValueError as exc:
        raise HTTPException(
            416, "range not satisfiable", headers={"Content-Range": f"bytes */{size}"}
        ) from exc

    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    length = end - start + 1

    def chunks():
        with open(path, "rb") as handle:
            handle.seek(start)
            remaining = length
            while remaining > 0:
                block = handle.read(min(1 << 20, remaining))
                if not block:
                    break
                remaining -= len(block)
                yield block

    headers = {
        "Content-Length": str(length),
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    return StreamingResponse(chunks(), status_code=status, media_type=media_type, headers=headers)


@app.delete("/api/items/{item_key}")
def delete_item(item_key: str, remove_file: bool = False) -> dict:
    item = db.delete_item(item_key, remove_file=remove_file)
    if not item:
        raise HTTPException(404, "item not found")
    return {"ok": True, "removed_file": bool(remove_file)}


# ------------------------------------------------------------------ subscriptions
@app.get("/api/subscriptions")
def get_subscriptions() -> dict:
    return {
        "subscriptions": subscriptions.list_subs(),
        "timer": subscriptions.timer_status(),
    }


@app.post("/api/subscriptions")
def create_subscription(payload: dict = Body(...)) -> dict:
    urls = _clean_urls(payload.get("url"))
    already = subscriptions.find_sub_for_url(urls[0])
    try:
        sub_id = subscriptions.create_sub(
            url=urls[0],
            name=str(payload.get("name") or "").strip()[:120],
            kind=str(payload.get("kind") or "video"),
            quality=str(payload.get("quality") or "1080"),
            interval_minutes=int(payload.get("interval_minutes") or 360),
            scan_limit=int(payload.get("scan_limit") or 500),
            max_new=int(payload.get("max_new") or 10),
            max_duration=int(payload.get("max_duration") or 0),
            min_duration=int(payload.get("min_duration") or 0),
            skip_live=bool(payload.get("skip_live", True)),
            destination=str(payload.get("destination") or ""),
            enabled=bool(payload.get("enabled", True)),
            backfill=bool(payload.get("backfill", True)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "id": sub_id, "existing": bool(already), "subscriptions": subscriptions.list_subs()}


@app.post("/api/subscriptions/{sub_id}")
def patch_subscription(sub_id: int, payload: dict = Body(...)) -> dict:
    sub = subscriptions.update_sub(sub_id, **payload)
    if not sub:
        raise HTTPException(404, "subscription not found")
    return {"ok": True, "subscription": sub}


@app.delete("/api/subscriptions/{sub_id}")
def remove_subscription(sub_id: int) -> dict:
    if not subscriptions.delete_sub(sub_id):
        raise HTTPException(404, "subscription not found")
    return {"ok": True}


@app.post("/api/subscriptions/{sub_id}/run")
def run_subscription_now(sub_id: int) -> dict:
    if not subscriptions.get_sub(sub_id):
        raise HTTPException(404, "subscription not found")
    threading.Thread(
        target=lambda: subscriptions.run_due(force_ids=[sub_id]), name=f"sub-run-{sub_id}", daemon=True
    ).start()
    return {"ok": True, "started": True}


@app.post("/api/subscriptions/timer/install")
def install_subscription_timer(payload: dict = Body(default={})) -> dict:
    return subscriptions.install_timer(int(payload.get("every") or 30))


@app.post("/api/subscriptions/timer/uninstall")
def uninstall_subscription_timer() -> dict:
    return subscriptions.uninstall_timer()


# ------------------------------------------------------------------ engine
@app.post("/api/engine/update")
def engine_update(payload: dict = Body(default={})) -> dict:
    global _update_state
    channel = str(payload.get("channel") or db.load_settings().get("engine_channel") or "stable")
    if _update_state.get("running"):
        return {"ok": False, "message": "an update is already running", "state": _update_state}
    _update_state = {"running": True, "message": "updating engine…", "detail": "", "channel": channel}

    import threading

    def work() -> None:
        global _update_state
        result = engine.update_engine(channel)
        _update_state = {
            "running": False,
            "message": result.get("message", ""),
            "detail": result.get("detail", "")[-1200:],
            "channel": channel,
            "ok": result.get("ok", False),
            "seconds": result.get("seconds"),
            "finished_at": time.time(),
        }
        db.add_event(None, "info" if result.get("ok") else "error", result.get("message", ""))

    threading.Thread(target=work, name="engine-update", daemon=True).start()
    return {"ok": True, "started": True, "channel": channel}
