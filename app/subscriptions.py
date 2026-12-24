"""Subscriptions: a source URL + filters + a schedule.

A subscription is *data*, not a cron line with options baked in. Dedupe lives in the database
(`jobs` + `items` know what was downloaded, is in flight or already failed) — deliberately **not**
in yt-dlp's `--download-archive`, which records ids for entries it only enumerated and silently
marks whole catalogues as done.

Headless entry point (what the systemd timer calls):

    python -m app.subscriptions run-due --wait --timeout 5400
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
import time
import urllib.parse

from . import db, engine

ARCHIVE_DIR = db.DATA_DIR / "archives"
ACTIVE_STATUSES = ("queued", "running", "probing", "retry_wait")
TERMINAL_STATUSES = ("done", "failed", "cancelled", "skipped")

# A bare channel URL only exposes a spotlight section (often 1-2 videos). The real catalogue
# lives in the tabs. yt-dlp errors on missing tabs, which we tolerate per-tab.
CHANNEL_TABS = ("/videos", "/shorts", "/streams", "/playlists", "/podcasts", "/releases")
_CHANNEL_ROOT_RE = re.compile(
    r"^https?://(?:www\.|m\.)?youtube\.com/(?:@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)/?$",
    re.I,
)


def channel_tabs(url: str) -> list[str]:
    """Expand a bare channel URL into the tabs that actually list its uploads."""
    clean = (url or "").strip().split("?")[0].split("#")[0].rstrip("/")
    if not clean:
        return []
    if any(clean.lower().endswith(tab) for tab in CHANNEL_TABS):
        return [url]
    if _CHANNEL_ROOT_RE.match(clean):
        return [clean + "/videos", clean + "/shorts"]
    return [url]  # playlist, single video, anything else: as-is


# ------------------------------------------------------------------ storage


def _archive_path(sub_id: int) -> str:
    # resolved at call time so a relocated data dir (tests, --data-dir) is honoured
    archive_dir = db.DATA_DIR / "archives"
    archive_dir.mkdir(parents=True, exist_ok=True)
    return str(archive_dir / f"sub-{sub_id}.archive")


def _row(row) -> dict | None:
    return dict(row) if row else None


def list_subs() -> list[dict]:
    rows = db.connect().execute("SELECT * FROM subscriptions ORDER BY id").fetchall()
    out = [dict(r) for r in rows]
    conn = db.connect()
    for sub in out:
        counts = conn.execute(
            "SELECT status, COUNT(*) AS n FROM jobs WHERE subscription_id=? "
            "AND status NOT IN ('done','failed','cancelled') GROUP BY status",
            (sub["id"],),
        ).fetchall()
        sub["active_jobs"] = sum(r["n"] for r in counts)
        total = conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE subscription_id=? AND status='done'",
            (sub["id"],),
        ).fetchone()
        sub["done_jobs"] = total["n"] if total else 0
    return out


def get_sub(sub_id: int) -> dict | None:
    return _row(
        db.connect().execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
    )


def normalise_channel_url(url: str) -> str:
    """Identity for a subscription source: scheme/host case, query, fragment and slash noise gone."""
    parsed = urllib.parse.urlsplit((url or "").strip())
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").rstrip("/")
    return f"{parsed.scheme.lower()}://{host}{path}" if host else (url or "").strip().rstrip("/")


def find_sub_for_url(url: str) -> dict | None:
    wanted = normalise_channel_url(url)
    for sub in list_subs():
        if normalise_channel_url(str(sub.get("url") or "")) == wanted:
            return sub
    return None


def create_sub(
    *,
    url: str,
    name: str = "",
    kind: str = "video",
    quality: str = "1080",
    interval_minutes: int = 360,
    scan_limit: int = 500,
    max_new: int = 10,
    min_duration: int = 0,
    max_duration: int = 0,
    skip_live: bool = True,
    destination: str = "",
    enabled: bool = True,
    backfill: bool = True,
) -> int:
    if not str(url).startswith(("http://", "https://")):
        raise ValueError("subscription URL must be http(s)")
    kind = kind if kind in ("video", "audio") else "video"

    # Idempotent: subscribing to a channel twice is a footgun, not a feature.
    existing = find_sub_for_url(url)
    if existing:
        return int(existing["id"])

    conn = db.connect()
    now = time.time()
    with conn:
        cur = conn.execute(
            "INSERT INTO subscriptions(name,url,kind,quality,interval_minutes,scan_limit,max_new,"
            "min_duration,max_duration,skip_live,destination,enabled,created_at,next_run_at,backfill) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                name or url,
                url,
                kind,
                str(quality),
                max(5, int(interval_minutes)),
                max(1, int(scan_limit)),
                max(1, int(max_new)),
                max(0, int(min_duration)),
                max(0, int(max_duration)),
                1 if skip_live else 0,
                destination or "",
                1 if enabled else 0,
                now,
                now + max(5, int(interval_minutes)) * 60,
                1 if backfill else 0,
            ),
        )
    sub_id = int(cur.lastrowid)
    with conn:
        conn.execute(
            "UPDATE subscriptions SET archive_path=? WHERE id=?", (_archive_path(sub_id), sub_id)
        )
    db.add_event(None, "info", f"subscription {sub_id} added: {url}")
    return sub_id


def update_sub(sub_id: int, **fields) -> dict | None:
    allowed = {
        "name", "url", "kind", "quality", "interval_minutes", "scan_limit", "max_new",
        "min_duration", "max_duration", "skip_live", "destination", "enabled", "backfill",
    }
    clean = {k: v for k, v in fields.items() if k in allowed}
    if not clean:
        return get_sub(sub_id)
    if "enabled" in clean:
        clean["enabled"] = 1 if clean["enabled"] else 0
    if "skip_live" in clean:
        clean["skip_live"] = 1 if clean["skip_live"] else 0
    if "backfill" in clean:
        clean["backfill"] = 1 if clean["backfill"] else 0
    if "interval_minutes" in clean and clean["interval_minutes"]:
        clean["interval_minutes"] = max(5, int(clean["interval_minutes"]))
    conn = db.connect()
    sets = ", ".join(f"{k}=?" for k in clean)
    with conn:
        conn.execute(f"UPDATE subscriptions SET {sets} WHERE id=?", (*clean.values(), sub_id))
    return get_sub(sub_id)


def delete_sub(sub_id: int) -> bool:
    sub = get_sub(sub_id)
    if not sub:
        return False
    conn = db.connect()
    with conn:
        conn.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))
        conn.execute("UPDATE jobs SET subscription_id=NULL WHERE subscription_id=?", (sub_id,))
    if sub.get("archive_path") and os.path.isfile(sub["archive_path"]):
        try:
            os.remove(sub["archive_path"])
        except OSError:
            pass
    db.add_event(None, "info", f"subscription {sub_id} deleted ({sub.get('name') or sub.get('url')})")
    return True


# ------------------------------------------------------------------ archive


def read_archive(path: str | None) -> set[str]:
    """yt-dlp archive lines look like `youtube dQw4w9WgXcQ`."""
    ids: set[str] = set()
    if not path or not os.path.isfile(path):
        return ids
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                parts = line.strip().split()
                if parts:
                    ids.add(parts[-1])
    except OSError:
        pass
    return ids


# ------------------------------------------------------------------ selection


def passes_filters(entry: dict, sub: dict) -> bool:
    if sub.get("skip_live") and entry.get("is_live"):
        return False
    duration = entry.get("duration")
    if duration:
        minimum = int(sub.get("min_duration") or 0)
        maximum = int(sub.get("max_duration") or 0)
        if minimum and duration < minimum:
            return False
        if maximum and duration > maximum:
            return False
    return True


def select_new(
    entries: list[dict],
    *,
    archived: set[str],
    library_ids: set[str],
    active_urls: set[str],
    attempted_urls: set[str],
    sub: dict,
    backfill: bool | None = None,
) -> list[dict]:
    """Pick items that are not already downloaded/queued.

    backfill=True  → walk the whole window, skipping known items (fills the catalogue).
    backfill=False → stop at the frontier (first downloaded or in-flight item).

    Items that were already *tried* and failed are skipped without ending the walk —
    one broken video at the top must not freeze the subscription forever. Filtered items
    (too long, live) are stepped over too.
    """
    if backfill is None:
        backfill = bool(int(sub.get("backfill", 1)))
    picked: list[dict] = []
    limit = max(1, int(sub.get("max_new") or 10))
    for entry in entries:
        if len(picked) >= limit:
            break
        vid = entry.get("video_id")
        url = entry.get("url")
        if not url:
            continue
        frontier = (bool(vid) and (vid in archived or vid in library_ids)) or url in active_urls
        if frontier:
            if backfill:
                continue
            break
        if url in attempted_urls:
            continue
        if not passes_filters(entry, sub):
            continue
        picked.append(entry)
    return picked


def _known_sets() -> tuple[set[str], set[str]]:
    """(in-flight URLs, already-attempted URLs) — the two behave differently on a walk."""
    rows = db.connect().execute("SELECT url, status FROM jobs").fetchall()
    active = {
        r["url"] for r in rows
        if r["status"] in ("queued", "running", "processing", "retry_wait")
    }
    attempted = {
        r["url"] for r in rows
        if r["status"] in ("failed", "needs_auth", "cancelled")
    }
    return active, attempted


def _library_ids() -> set[str]:
    rows = db.connect().execute("SELECT video_id FROM items").fetchall()
    return {r["video_id"] for r in rows if r["video_id"]}


# ------------------------------------------------------------------ running


def claim(sub_id: int, *, force: bool = False) -> dict | None:
    """Atomically take a subscription for this run (two runners can't double-run it)."""
    conn = db.connect()
    now = time.time()
    with conn:
        if force:
            row = conn.execute(
                "UPDATE subscriptions SET last_run_at=?, next_run_at=? "
                "WHERE id=? AND enabled=1 RETURNING *",
                (now, now + 60, sub_id),
            ).fetchone()
        else:
            row = conn.execute(
                "UPDATE subscriptions SET last_run_at=?, next_run_at=? "
                "WHERE id=? AND enabled=1 AND next_run_at<=? RETURNING *",
                (now, now + 60, sub_id, now),
            ).fetchone()
    return _row(row)


def due_ids(now: float | None = None) -> list[int]:
    now = now or time.time()
    rows = db.connect().execute(
        "SELECT id FROM subscriptions WHERE enabled=1 AND next_run_at<=? ORDER BY id",
        (now,),
    ).fetchall()
    return [r["id"] for r in rows]


def run_subscription(
    sub: dict,
    settings: dict,
    *,
    wait: bool = False,
    timeout: float = 3600,
    keep_next_run: bool = True,
) -> dict:
    """Expand the source (all channel tabs), enqueue what's missing, optionally wait."""
    sub_id = sub["id"]
    archive_path = sub.get("archive_path") or _archive_path(sub_id)
    interval = max(5, int(sub.get("interval_minutes") or 360))
    scan = max(1, int(sub.get("scan_limit") or 500))
    backfill = bool(int(sub.get("backfill", 1)))

    cfg = dict(settings)
    cfg["playlist_limit"] = scan
    if sub.get("destination"):
        cfg["download_dir"] = os.path.expanduser(sub["destination"])

    started = time.time()
    library_ids = _library_ids()
    active_urls, attempted_urls = _known_sets()

    sources = channel_tabs(sub["url"])
    scanned = 0
    picked: list[dict] = []
    failures: list[str] = []
    for source in sources:
        try:
            entries = engine.expand_playlist(source, cfg)
        except Exception as exc:  # a missing tab must not kill the whole subscription
            failures.append(f"{source.rsplit('/', 1)[-1]}: {str(exc)[:120]}")
            continue
        scanned += len(entries)
        picked.extend(
            select_new(
                entries,
                archived=set(),  # DB is the source of truth; see note below
                library_ids=library_ids,
                active_urls=active_urls,
                attempted_urls=attempted_urls,
                sub=sub,
                backfill=backfill,
            )
        )

    if not scanned:
        from .classify import classify

        detail = "; ".join(failures) or "no entries returned"
        cls = classify(detail)
        retry_at = time.time() + (900 if cls.retryable else interval * 60)
        conn = db.connect()
        with conn:
            conn.execute(
                "UPDATE subscriptions SET last_status='error', last_message=?, next_run_at=?, "
                "last_new=0 WHERE id=?",
                (f"{cls.error_class}: {detail[:400]}", retry_at, sub_id),
            )
        db.add_event(None, "error", f"subscription {sub_id} failed to expand: {detail[:300]}")
        return {"id": sub_id, "ok": False, "error": detail, "error_class": cls.error_class,
                "created": 0, "job_ids": []}

    # tabs are scanned separately; de-duplicate (a spotlight can repeat a video)
    unique: dict[str, dict] = {}
    for entry in picked:
        unique.setdefault(entry.get("video_id") or entry["url"], entry)
    picked = list(unique.values())[: max(1, int(sub.get("max_new") or 10))]

    job_ids: list[int] = []
    for entry in picked:
        job_id = db.create_job(
            url=entry["url"],
            kind=sub.get("kind") or "video",
            quality=str(sub.get("quality") or "1080"),
            max_attempts=int(settings.get("max_attempts") or 4),
            playlist_title=sub.get("name") or sub.get("url"),
            playlist_index=entry.get("playlist_index"),
            subscription_id=sub_id,
            options={
                # Deliberately no `download_archive`: yt-dlp records ids for entries it never
                # downloaded when it walks a playlist (seen twice here), which silently marks
                # whole catalogues as "done". The jobs/items tables are the source of truth.
                "kind": sub.get("kind") or "video",
                "quality": str(sub.get("quality") or "1080"),
                **({"download_dir": os.path.expanduser(sub["destination"])} if sub.get("destination") else {}),
            },
        )
        job_ids.append(job_id)
        db.add_event(job_id, "info", f"queued by subscription {sub_id} ({sub.get('name')})")

    summary = {
        "id": sub_id,
        "name": sub.get("name"),
        "ok": True,
        "sources": sources,
        "scanned": scanned,
        "created": len(job_ids),
        "job_ids": job_ids,
        "backfill": backfill,
        "failed_tabs": failures,
        "seconds": round(time.time() - started, 1),
    }

    # "800 scanned" + max_new lets the user see how much of the catalogue is left to pull.
    if picked:
        remaining = "backfilling" if backfill else "new only"
        message = f"{len(job_ids)} new of {scanned} scanned ({remaining})"
    else:
        message = f"nothing new ({scanned} scanned, all known)"
    if failures:
        message += f"; skipped tabs: {len(failures)}"

    conn = db.connect()
    with conn:
        conn.execute(
            "UPDATE subscriptions SET last_status=?, last_message=?, last_new=?, next_run_at=? "
            "WHERE id=?",
            (
                "queued" if job_ids else "idle",
                message,
                len(job_ids),
                time.time() + interval * 60 if keep_next_run else time.time() + 60,
                sub_id,
            ),
        )

    if wait and job_ids:
        summary["results"] = wait_for_jobs(job_ids, timeout=timeout)
        done = sum(1 for r in summary["results"].values() if r == "done")
        failed = sum(1 for r in summary["results"].values() if r in ("failed", "needs_auth"))
        with conn:
            conn.execute(
                "UPDATE subscriptions SET last_status=?, last_message=? WHERE id=?",
                (
                    "ok" if not failed else ("partial" if done else "error"),
                    f"{done} done, {failed} failed of {len(job_ids)}",
                    sub_id,
                ),
            )
        summary["done"] = done
        summary["failed"] = failed
    return summary


def wait_for_jobs(job_ids: list[int], timeout: float = 3600, poll: float = 2.0) -> dict[int, str]:
    deadline = time.time() + timeout
    remaining = set(job_ids)
    results: dict[int, str] = {}
    while remaining and time.time() < deadline:
        for job_id in list(remaining):
            job = db.get_job(job_id)
            if not job:
                results[job_id] = "missing"
                remaining.discard(job_id)
            elif job["status"] in TERMINAL_STATUSES:
                results[job_id] = job["status"]
                remaining.discard(job_id)
        if remaining:
            time.sleep(poll)
    for job_id in remaining:
        results[job_id] = "timeout"
    return results


def run_due(*, wait: bool = False, force_ids: list[int] | None = None,
            timeout: float = 3600) -> list[dict]:
    """Run every due subscription (or the given ids) and return per-subscription summaries."""
    db.init_db()
    settings = db.load_settings()
    targets: list[dict] = []
    if force_ids:
        for sub_id in force_ids:
            claimed = claim(sub_id, force=True)
            if claimed:
                targets.append(claimed)
    else:
        for sub_id in due_ids():
            claimed = claim(sub_id, force=False)
            if claimed:
                targets.append(claimed)

    out = []
    for sub in targets:
        out.append(run_subscription(sub, settings, wait=False, timeout=timeout))
    if wait:
        # Headless runs must actually download, not just queue: the systemd timer works
        # with the GUI closed, so this process has to be its own worker.
        from .worker import RUNNER

        RUNNER.start()
        try:
            for summary in out:
                if summary.get("job_ids"):
                    results = wait_for_jobs(summary["job_ids"], timeout=timeout)
                    summary["results"] = results
                    summary["done"] = sum(1 for r in results.values() if r == "done")
                    summary["failed"] = sum(1 for r in results.values() if r in ("failed", "needs_auth"))
                    conn = db.connect()
                    with conn:
                        conn.execute(
                            "UPDATE subscriptions SET last_status=?, last_message=? WHERE id=?",
                            (
                                "ok" if not summary["failed"] else ("partial" if summary["done"] else "error"),
                                f"{summary['done']} done, {summary['failed']} failed of {len(results)}",
                                summary["id"],
                            ),
                        )
        finally:
            RUNNER.stop()
    return out


# ------------------------------------------------------------------ systemd


UNIT_DIR = os.path.expanduser("~/.config/systemd/user")
SERVICE_NAME = "media-vault-subscriptions.service"
TIMER_NAME = "media-vault-subscriptions.timer"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def install_timer(interval_minutes: int = 30) -> dict:
    python = os.path.join(PROJECT_ROOT, ".venv", "bin", "python")
    if not os.path.isfile(python):
        python = "python3"
    os.makedirs(UNIT_DIR, exist_ok=True)
    service = f"""[Unit]
Description=Media Vault — process due subscriptions
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory={PROJECT_ROOT}
ExecStart={python} -m app.subscriptions run-due --wait --timeout 5400
Nice=10
IOSchedulingClass=idle
"""
    timer = f"""[Unit]
Description=Media Vault — check subscriptions every {interval_minutes} minutes

[Timer]
OnBootSec=3min
OnUnitActiveSec={interval_minutes}min
Persistent=true

[Install]
WantedBy=timers.target
"""
    for name, content in ((SERVICE_NAME, service), (TIMER_NAME, timer)):
        path = os.path.join(UNIT_DIR, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)

    def run(*cmd: str) -> tuple[int, str]:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return proc.returncode, (proc.stdout + proc.stderr).strip()

    run("systemctl", "--user", "daemon-reload")
    code, out = run("systemctl", "--user", "enable", "--now", TIMER_NAME)
    return {
        "ok": code == 0,
        "detail": out,
        "unit_dir": UNIT_DIR,
        "service": os.path.join(UNIT_DIR, SERVICE_NAME),
        "timer": os.path.join(UNIT_DIR, TIMER_NAME),
    }


def timer_status() -> dict:
    proc = subprocess.run(
        ["systemctl", "--user", "list-timers", TIMER_NAME, "--all", "--no-pager"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    enabled = subprocess.run(
        ["systemctl", "--user", "is-enabled", TIMER_NAME], capture_output=True, text=True, timeout=30
    )
    return {"installed": os.path.isfile(os.path.join(UNIT_DIR, TIMER_NAME)),
            "enabled": enabled.stdout.strip(), "list": proc.stdout.strip()}


def uninstall_timer() -> dict:
    subprocess.run(["systemctl", "--user", "disable", "--now", TIMER_NAME],
                   capture_output=True, text=True, timeout=60)
    removed = []
    for name in (SERVICE_NAME, TIMER_NAME):
        path = os.path.join(UNIT_DIR, name)
        if os.path.isfile(path):
            os.remove(path)
            removed.append(path)
    subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=60)
    return {"ok": True, "removed": removed}


# ------------------------------------------------------------------ headless CLI

if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="app.subscriptions")
    parser.add_argument("action", choices=["run-due", "run", "list"])
    parser.add_argument("ids", nargs="*", type=int)
    parser.add_argument("--wait", action="store_true")
    parser.add_argument("--timeout", type=float, default=3600)
    args = parser.parse_args()

    if args.action == "list":
        print(json.dumps(list_subs(), indent=2, default=str))
    elif args.action == "run":
        for summary in run_due(wait=args.wait, force_ids=args.ids, timeout=args.timeout):
            print(json.dumps(summary, default=str))
    else:
        for summary in run_due(wait=args.wait, timeout=args.timeout):
            print(json.dumps(summary, default=str))
