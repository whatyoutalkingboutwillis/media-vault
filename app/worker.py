"""Queue supervisor: claims jobs, runs them on threads, owns retry/backoff policy."""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
import threading
import time
import traceback

from . import db
from . import engine
from . import maintenance

TERMINAL = {"done", "failed", "cancelled", "skipped"}
BACKOFF_BASE = 30
BACKOFF_CAP = 900
MIN_FREE_BYTES = 2 * 2 ** 30  # stop claiming work below this much free space


def notify(settings: dict, title: str, body: str) -> None:
    """Optional desktop notification. Silent no-op when disabled or unavailable."""
    if not settings.get("notify_on_done"):
        return
    exe = shutil.which("notify-send")
    if not exe:
        return
    try:
        subprocess.run(
            [exe, "--app-name=Media Vault", str(title)[:120], str(body)[:300]],
            timeout=5,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


def _backoff(attempts: int) -> float:
    delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** max(0, attempts - 1)))
    return delay * random.uniform(0.85, 1.2)


def _meta_subset(info: dict) -> dict:
    keys = (
        "id title uploader channel duration upload_date webpage_url ext format_id "
        "resolution fps vcodec acodec filesize description tags channel_url live_status"
    ).split()
    meta = {k: info.get(k) for k in keys if info.get(k) is not None}
    if isinstance(meta.get("description"), str):
        meta["description"] = meta["description"][:2000]
    return meta


class Runner:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._threads: dict[int, threading.Thread] = {}
        self._cancel: dict[int, threading.Event] = {}
        self._stop = threading.Event()
        self._supervisor: threading.Thread | None = None
        self._last_tick = 0.0

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._supervisor and self._supervisor.is_alive():
            return
        self._stop.clear()
        recovered = db.recover_orphans()
        if recovered:
            db.add_event(None, "warn", f"requeued {recovered} orphaned job(s) after restart")
        self._supervisor = threading.Thread(target=self._loop, name="queue-supervisor", daemon=True)
        self._supervisor.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for event in self._cancel.values():
                event.set()

    # ------------------------------------------------------------- control
    def cancel(self, job_id: int) -> bool:
        with self._lock:
            event = self._cancel.get(job_id)
        job = db.get_job(job_id)
        if not job:
            return False
        if event:
            event.set()
            db.add_event(job_id, "info", "cancel requested")
            return True
        if job["status"] in ("queued", "retry_wait", "needs_auth"):
            db.update_job(job_id, status="cancelled", finished_at=time.time(), progress=0)
            db.add_event(job_id, "info", "job cancelled before it started")
            return True
        return False

    def retry(self, job_id: int) -> bool:
        job = db.get_job(job_id)
        if not job:
            return False
        db.update_job(
            job_id,
            status="queued",
            attempts=0,
            available_at=0.0,
            progress=0,
            speed=None,
            eta=None,
            error_class=None,
            error_message=None,
            error_hint=None,
            finished_at=None,
            started_at=None,
        )
        db.add_event(job_id, "info", "requeued by user")
        return True

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for t in self._threads.values() if t.is_alive())

    # ------------------------------------------------------------- supervisor
    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                settings = db.load_settings()
                now = time.time()
                conn = db.connect()
                with conn:
                    conn.execute(
                        "UPDATE jobs SET status='queued', available_at=0 "
                        "WHERE status='retry_wait' AND available_at<=?",
                        (now,),
                    )
                if self._disk_is_full(settings):
                    time.sleep(15)  # leave jobs queued; do not burn attempts on a full disk
                    continue
                limit = max(1, min(6, int(settings.get("max_parallel_jobs") or 2)))
                while self.running_count() < limit and not self._stop.is_set():
                    job = self._claim(now)
                    if not job:
                        break
                    thread = threading.Thread(
                        target=self._run_job, args=(job, settings), name=f"job-{job['id']}", daemon=True
                    )
                    with self._lock:
                        self._threads[job["id"]] = thread
                        self._cancel[job["id"]] = threading.Event()
                    thread.start()
                with self._lock:
                    self._threads = {k: t for k, t in self._threads.items() if t.is_alive()}
            except Exception:  # keep the supervisor alive no matter what
                db.add_event(None, "error", "supervisor error: " + traceback.format_exc()[-1200:])
            time.sleep(0.75)

    def _disk_is_full(self, settings: dict) -> bool:
        """Refuse to start downloads when the target filesystem is nearly full.

        Leaving jobs queued beats failing them: a full disk is an environment problem the user
        fixes once, not a per-job error worth burning retries on.
        """
        try:
            target = os.path.expanduser(str(settings.get("download_dir") or "~/Videos/YouTube"))
            while not os.path.exists(target) and os.path.dirname(target) != target:
                target = os.path.dirname(target)
            free = shutil.disk_usage(target).free
        except OSError:
            return False
        if free >= MIN_FREE_BYTES:
            self._disk_warned = 0.0
            return False
        if time.time() - getattr(self, "_disk_warned", 0.0) > 3600:
            self._disk_warned = time.time()
            db.add_event(
                None,
                "error",
                f"disk full: only {free / 2 ** 30:.1f} GiB free at {target} — holding the queue",
            )
        return True

    def _claim(self, now: float) -> dict | None:
        conn = db.connect()
        with conn:
            row = conn.execute(
                "UPDATE jobs SET status='running', started_at=?, attempts=attempts+1, runner_pid=? "
                "WHERE id = (SELECT id FROM jobs WHERE status='queued' AND available_at<=? "
                "ORDER BY priority DESC, id LIMIT 1) RETURNING *",
                (now, os.getpid(), now),
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------- job
    def _run_job(self, job: dict, settings: dict) -> None:
        job_id = job["id"]
        with self._lock:
            cancel_event = self._cancel.get(job_id) or threading.Event()
            self._cancel[job_id] = cancel_event
        job_options = {}
        try:
            job_options = json.loads(job.get("options_json") or "{}")
        except json.JSONDecodeError:
            pass
        if job_options:
            settings = {**settings, **job_options}

        db.add_event(job_id, "info", f"starting {job['url']} ({job['kind']}/{job['quality']})")
        last_update = [0.0]

        download_dir = os.path.expanduser(str(settings.get("download_dir") or "~/Videos/YouTube"))
        try:
            free = shutil.disk_usage(download_dir).free
        except OSError:
            free = None
        if free is not None and free < 100 * 1024**2:
            db.update_job(
                job_id,
                status="failed",
                finished_at=time.time(),
                error_class="environment",
                error_message=f"only {free / 1024**2:.0f} MiB free in {download_dir}",
                error_hint="Free some space, then press Retry.",
            )
            db.add_event(job_id, "error", "not enough free disk space")
            with self._lock:
                self._cancel.pop(job_id, None)
            return

        def on_progress(data: dict) -> None:
            now = time.time()
            if now - last_update[0] < 0.4:
                return
            last_update[0] = now
            fields = {
                "progress": round(data.get("progress") or 0, 2),
                "speed": data.get("speed"),
                "eta": data.get("eta"),
                "downloaded_bytes": data.get("downloaded_bytes"),
                "total_bytes": data.get("total_bytes"),
            }
            for key in ("title", "uploader", "duration", "video_id", "thumbnail"):
                if data.get(key):
                    fields[key] = data[key]
            db.update_job(job_id, **fields)

        def on_status(status: str) -> None:
            if status == "processing":
                db.update_job(job_id, status="processing", progress=99.0, speed=None, eta=None)

        result = None
        try:
            result = engine.download(
                job_id=job_id,
                url=job["url"],
                kind=job["kind"],
                quality=job["quality"],
                settings=settings,
                cancel_event=cancel_event,
                on_progress=on_progress,
                on_status=on_status,
            )
        except BaseException as exc:  # engine should not leak, but never lose a job
            db.add_event(job_id, "error", "engine crashed: " + traceback.format_exc()[-1500:])
            from .classify import classify

            cls = classify(str(exc))
            result = engine.EngineResult(
                ok=False,
                error_class=cls.error_class,
                error_message=str(exc)[:2000],
                hint=cls.hint,
            )
        finally:
            with self._lock:
                self._cancel.pop(job_id, None)

        if result is None:
            return

        if result.cancelled:
            db.update_job(
                job_id,
                status="cancelled",
                finished_at=time.time(),
                speed=None,
                eta=None,
                error_class="cancelled",
                error_message="cancelled by user",
                error_hint="Cancelled.",
            )
            db.add_event(job_id, "info", "job cancelled")
            return

        if result.error_class == "skipped":
            # nothing was downloaded because the archive already had it — not an error
            db.update_job(
                job_id,
                status="skipped",
                progress=100,
                speed=None,
                eta=0,
                finished_at=time.time(),
                error_class=None,
                error_message=None,
                error_hint=None,
                client_used=result.client_used,
            )
            db.add_event(job_id, "info", "skipped: already in the subscription archive")
            return

        if result.ok and result.info:
            self._finish_ok(job, result, settings)
            return

        self._finish_failed(job, result, settings)

    def _finish_ok(self, job: dict, result, settings: dict) -> None:
        info = result.info or {}
        job_id = job["id"]
        path = result.path

        if db.get_job(job_id) is None:  # deleted while running — don't resurrect it
            db.add_event(
                None,
                "warn",
                f"job {job_id} was removed while running; output left at {path or 'unknown'}",
            )
            return

        if not path or not os.path.isfile(path):
            # A finished stream is not a usable file: postprocessing may have failed.
            db.update_job(
                job_id,
                status="failed",
                progress=0,
                speed=None,
                eta=None,
                finished_at=time.time(),
                error_class="unknown",
                error_message="download finished but no output file was found on disk",
                error_hint="Check the job log and the download folder; postprocessing may have failed.",
            )
            db.add_event(job_id, "error", "no output file after postprocessing — marked failed")
            return

        filesize = None
        ext = os.path.splitext(path)[1].lstrip(".")
        try:
            filesize = os.path.getsize(path)
        except OSError:
            filesize = None
        db.update_job(
            job_id,
            status="done",
            progress=100,
            speed=None,
            eta=0,
            finished_at=time.time(),
            output_path=path,
            filesize=filesize,
            title=info.get("title"),
            uploader=info.get("uploader") or info.get("channel"),
            duration=info.get("duration"),
            video_id=info.get("id"),
            thumbnail=info.get("thumbnail"),
            client_used=result.client_used,
            error_class=None,
            error_message=None,
            error_hint=None,
        )
        db.add_item(
            {
                "video_id": info.get("id") or f"job-{job_id}",
                "title": info.get("title"),
                "uploader": info.get("uploader") or info.get("channel"),
                "duration": info.get("duration"),
                "kind": job["kind"],
                "ext": ext,
                "path": path,
                "filesize": filesize,
                "format_id": info.get("format_id"),
                "thumbnail": info.get("thumbnail"),
                "meta": _meta_subset(info),
            }
        )
        swept = maintenance.sweep_temp_siblings(path)
        db.add_event(
            job_id,
            "info",
            f"done → {path} via {result.client_used}"
            + (f" (removed {swept} merge leftover)" if swept else ""),
        )
        notify(settings, "Download finished", info.get("title") or job["url"])

    def _finish_failed(self, job: dict, result, settings: dict) -> None:
        job_id = job["id"]
        attempts = int(job.get("attempts") or 1)
        max_attempts = int(job.get("max_attempts") or settings.get("max_attempts") or 4)
        message = result.error_message or "unknown error"
        error_class = result.error_class or "unknown"
        hint = result.hint or ""
        from .classify import classify

        cls = classify(message)
        retryable = cls.retryable

        if error_class == "auth" or cls.error_class == "auth":
            status = "needs_auth"
            hint = (
                "Blocked by a bot/sign-in wall. Open Settings → Cookies, pick your browser "
                "or a cookies.txt export, then press Retry. Also make sure the engine is current."
            )
        elif retryable and attempts < max_attempts:
            delay = _backoff(attempts)
            db.update_job(
                job_id,
                status="retry_wait",
                available_at=time.time() + delay,
                speed=None,
                eta=None,
                error_class=error_class,
                error_message=message[:2000],
                error_hint=hint,
                client_used=result.client_used,
            )
            db.add_event(
                job_id,
                "warn",
                f"{error_class}: retry {attempts}/{max_attempts} in {int(delay)}s — {message[:300]}",
            )
            return
        else:
            status = "failed"

        db.update_job(
            job_id,
            status=status,
            finished_at=time.time(),
            speed=None,
            eta=None,
            error_class=error_class,
            error_message=message[:2000],
            error_hint=hint,
            client_used=result.client_used,
        )
        db.add_event(job_id, "error", f"{error_class}: {message[:600]}")
        if status in ("failed", "needs_auth"):
            notify(settings, "Download needs attention", f"{error_class}: {message[:140]}")


RUNNER = Runner()
