"""Paths, defaults and SQLite storage (WAL) for jobs, library items, events, settings."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

APP = "youtube-downloader"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP
DATA_DIR = Path(os.environ.get("MEDIA_VAULT_DATA", Path.home() / ".local" / "share" / APP))
DB_PATH = Path(os.environ.get("MEDIA_VAULT_DB", DATA_DIR / "app.db"))

DEFAULTS: dict[str, object] = {
    "download_dir": str(Path.home() / "Videos" / "YouTube"),
    "default_kind": "video",
    "video_quality": "1080",
    "audio_format": "mp3",
    "audio_quality": "0",
    "max_parallel_jobs": 2,
    "fragments": 2,
    "ratelimit": "",
    "sleep_requests": 0.0,
    "max_attempts": 4,
    "cookie_mode": "off",
    "cookie_browser": "firefox",
    "cookie_profile": "",
    "cookie_file": "",
    "impersonate": "",
    "js_runtime": "auto",
    "remote_components": True,
    "client_ladder": "default,web_embedded,mweb,android_vr",
    "impersonate_fallback": True,
    "embed_thumbnail": True,
    "embed_metadata": True,
    "sponsorblock": False,
    "playlist": False,
    "playlist_limit": 50,
    "proxy": "",
    "restrict_filenames": False,
    "engine_channel": "stable",
    "archive": False,
    "subscriptions_enabled": True,
    "verbose_logging": False,
    "notify_on_done": False,
    "output_template": "%(uploader,channel|Unknown)s/%(title).150B [%(id)s].%(ext)s",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    url             TEXT    NOT NULL,
    kind            TEXT    NOT NULL DEFAULT 'video',
    quality         TEXT    NOT NULL DEFAULT '1080',
    status          TEXT    NOT NULL DEFAULT 'queued',
    progress        REAL    NOT NULL DEFAULT 0,
    speed           REAL,
    eta             INTEGER,
    downloaded_bytes INTEGER,
    total_bytes     INTEGER,
    title           TEXT,
    uploader        TEXT,
    duration        REAL,
    video_id        TEXT,
    thumbnail       TEXT,
    playlist_title  TEXT,
    playlist_index  INTEGER,
    subscription_id INTEGER,
    attempts        INTEGER NOT NULL DEFAULT 0,
    max_attempts    INTEGER NOT NULL DEFAULT 4,
    available_at    REAL    NOT NULL DEFAULT 0,
    runner_pid      INTEGER,
    error_class     TEXT,
    error_message   TEXT,
    error_hint      TEXT,
    client_used     TEXT,
    cookie_mode     TEXT,
    output_path     TEXT,
    filesize        INTEGER,
    priority        INTEGER NOT NULL DEFAULT 0,
    created_at      REAL    NOT NULL,
    started_at      REAL,
    finished_at     REAL,
    options_json    TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, priority DESC, id);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON jobs(created_at DESC);

CREATE TABLE IF NOT EXISTS items (
    item_key    TEXT PRIMARY KEY,
    video_id    TEXT,
    title       TEXT,
    uploader    TEXT,
    duration    REAL,
    kind        TEXT,
    ext         TEXT,
    path        TEXT,
    filesize    INTEGER,
    format_id   TEXT,
    thumbnail   TEXT,
    added_at    REAL NOT NULL,
    meta_json   TEXT
);
CREATE INDEX IF NOT EXISTS idx_items_added ON items(added_at DESC);
CREATE INDEX IF NOT EXISTS idx_items_video ON items(video_id);

CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id  INTEGER,
    ts      REAL NOT NULL,
    level   TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_job ON events(job_id, id DESC);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT,
    url              TEXT NOT NULL,
    kind             TEXT NOT NULL DEFAULT 'video',
    quality          TEXT NOT NULL DEFAULT '1080',
    interval_minutes INTEGER NOT NULL DEFAULT 360,
    scan_limit       INTEGER NOT NULL DEFAULT 500,
    max_new          INTEGER NOT NULL DEFAULT 10,
    backfill         INTEGER NOT NULL DEFAULT 1,
    min_duration     INTEGER NOT NULL DEFAULT 0,
    max_duration     INTEGER NOT NULL DEFAULT 0,
    skip_live        INTEGER NOT NULL DEFAULT 1,
    destination      TEXT,
    enabled          INTEGER NOT NULL DEFAULT 1,
    created_at       REAL NOT NULL,
    last_run_at      REAL,
    next_run_at      REAL NOT NULL DEFAULT 0,
    last_status      TEXT,
    last_message     TEXT,
    last_new         INTEGER NOT NULL DEFAULT 0,
    archive_path     TEXT
);
"""


_local = threading.local()


def connect() -> sqlite3.Connection:
    """Thread-local connection (SQLite objects are not shareable across threads)."""
    conn: sqlite3.Connection | None = getattr(_local, "conn", None)
    if conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, timeout=15, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=8000")
        conn.execute("PRAGMA foreign_keys=ON")
        _local.conn = conn
    return conn


def init_db() -> None:
    conn = connect()
    conn.executescript(SCHEMA)
    _migrate(conn)
    with conn:
        for key, value in DEFAULTS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, json.dumps(value)),
            )


# Columns added after the first release; created here so old databases keep working.
_OPTIONAL_COLUMNS = {
    "jobs": {
        "playlist_index": "INTEGER",
        "client_used": "TEXT",
        "cookie_mode": "TEXT",
        "available_at": "REAL NOT NULL DEFAULT 0",
        "options_json": "TEXT",
        "subscription_id": "INTEGER",
        "runner_pid": "INTEGER",
    },
    "items": {"thumbnail": "TEXT", "format_id": "TEXT"},
    "subscriptions": {"backfill": "INTEGER NOT NULL DEFAULT 1"},
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in _OPTIONAL_COLUMNS.items():
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in columns.items():
            if name not in existing:
                try:
                    with conn:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                except sqlite3.OperationalError:
                    pass
    _migrate_items_key(conn)


def _migrate_items_key(conn: sqlite3.Connection) -> None:
    """Old databases keyed items by video_id only, so audio+video collided. Rebuild."""
    cols = [row["name"] for row in conn.execute("PRAGMA table_info(items)")]
    if not cols or "item_key" in cols:
        return
    with conn:
        conn.execute("ALTER TABLE items RENAME TO items_old")
        conn.executescript(SCHEMA)  # recreates items with item_key
        conn.execute(
            "INSERT OR REPLACE INTO items(item_key, video_id, title, uploader, duration, kind, ext,"
            " path, filesize, format_id, thumbnail, added_at, meta_json) "
            "SELECT video_id || ':' || COALESCE(kind, 'video'), video_id, title, uploader, duration,"
            " COALESCE(kind, 'video'), ext, path, filesize, format_id, thumbnail, added_at, meta_json "
            "FROM items_old"
        )
        conn.execute("DROP TABLE items_old")



# ---------------------------------------------------------------- settings

# key -> (kind, minimum, maximum); keeps garbage out of the DB so the worker never
# crashes on int("lots") and the UI never renders a blank control.
_SETTING_RULES: dict[str, tuple[str, float | None, float | None]] = {
    "max_parallel_jobs": ("int", 1, 6),
    "fragments": ("int", 1, 8),
    "max_attempts": ("int", 1, 10),
    "playlist_limit": ("int", 1, 500),
    "sleep_requests": ("float", 0, 30),
}

# Free-text settings that still must hold a value the engine understands.
_ENUM_SETTINGS: dict[str, set[str]] = {
    "video_quality": {"best", "2160", "1440", "1080", "720", "480", "360", "240", "144"},
    "audio_format": {"mp3", "m4a", "opus", "wav", "flac"},
    "cookie_mode": {"off", "browser", "file"},
    "cookie_browser": {"firefox", "chrome", "chromium", "brave", "edge", "opera", "vivaldi", "safari"},
    "js_runtime": {"auto", "node", "deno", "bun", "quickjs", "off"},
    "engine_channel": {"stable", "nightly"},
    "default_kind": {"video", "audio"},
}

_RATELIMIT_RE = re.compile(r"^(\d+(?:\.\d+)?\s*[KMGT]?)?$", re.I)


def _coerce_setting(key: str, value, default):
    rule = _SETTING_RULES.get(key)
    if rule:
        kind, low, high = rule
        number = float(str(value).strip()) if kind == "float" else int(str(value).strip())
        if low is not None and number < low:
            number = low
        if high is not None and number > high:
            number = high
        return float(number) if kind == "float" else int(number)
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        return int(str(value).strip())
    if isinstance(default, float):
        return float(str(value).strip())
    text = str(value).strip()
    if key == "ratelimit" and not _RATELIMIT_RE.match(text):
        raise ValueError(f"invalid rate limit: {text!r} (use e.g. 8M, 500K, or leave blank)")
    allowed = _ENUM_SETTINGS.get(key)
    if allowed is not None and text not in allowed:
        raise ValueError(f"invalid {key}: {text!r} (allowed: {', '.join(sorted(allowed))})")
    if len(text) > 2000:
        raise ValueError(f"{key} is too long")
    return text


def load_settings() -> dict[str, object]:
    """Always returns typed, in-range values — even if a legacy row holds garbage."""
    conn = connect()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    out = dict(DEFAULTS)
    for row in rows:
        key = row["key"]
        if key not in DEFAULTS:
            continue
        try:
            value = json.loads(row["value"])
        except json.JSONDecodeError:
            value = row["value"]
        try:
            out[key] = _coerce_setting(key, value, DEFAULTS[key])
        except (TypeError, ValueError):
            out[key] = DEFAULTS[key]
    return out


def save_settings(updates: dict[str, object]) -> dict[str, object]:
    """Validate, coerce and clamp. Raises ValueError so the API can answer 400."""
    conn = connect()
    clean: dict[str, object] = {}
    for key, value in updates.items():
        if key not in DEFAULTS:
            continue
        try:
            clean[key] = _coerce_setting(key, value, DEFAULTS[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid value for {key}: {value!r}") from exc
    with conn:
        for key, value in clean.items():
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)),
            )
    return load_settings()


# ---------------------------------------------------------------- jobs


JOB_FIELDS = (
    "url kind quality status progress speed eta downloaded_bytes total_bytes title uploader "
    "duration video_id thumbnail playlist_title attempts max_attempts available_at "
    "error_class error_message error_hint client_used cookie_mode output_path filesize "
    "priority created_at started_at finished_at"
).split()


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def get_job(job_id: int) -> dict | None:
    row = connect().execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return row_to_dict(row)


def list_jobs(limit: int = 300) -> list[dict]:
    rows = connect().execute(
        "SELECT * FROM jobs ORDER BY "
        "CASE status WHEN 'running' THEN 0 WHEN 'processing' THEN 0 WHEN 'queued' THEN 1 "
        "WHEN 'retry_wait' THEN 2 WHEN 'needs_auth' THEN 3 ELSE 4 END, "
        "priority DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def query_jobs(status: str = "finished", limit: int = 60, offset: int = 0) -> tuple[list[dict], int]:
    """Paged job reads. The UI poll takes `active` (small); the queue tab pages `finished`."""
    groups = {
        "active": ("queued", "running", "processing", "retry_wait", "needs_auth"),
        "finished": ("done", "failed", "cancelled", "skipped"),
    }
    params: list[object] = []
    if status in groups:
        where = f"WHERE status IN ({','.join('?' * len(groups[status]))})"
        params = list(groups[status])
    elif status and status != "all":
        where, params = "WHERE status = ?", [status]
    else:
        where = ""
    limit = max(1, min(int(limit or 60), 500))
    offset = max(0, int(offset or 0))
    columns = "id, " + ", ".join(JOB_FIELDS)
    conn = connect()
    total = conn.execute(f"SELECT COUNT(*) AS n FROM jobs {where}", params).fetchone()["n"]
    rows = conn.execute(
        f"SELECT {columns} FROM jobs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return [dict(row) for row in rows], total


def create_job(**fields) -> int:
    conn = connect()
    payload = {
        "url": fields["url"],
        "kind": fields.get("kind", "video"),
        "quality": fields.get("quality", "1080"),
        "status": "queued",
        "max_attempts": fields.get("max_attempts", 4),
        "created_at": time.time(),
        "available_at": 0.0,
        "priority": fields.get("priority", 0),
        "playlist_title": fields.get("playlist_title"),
        "playlist_index": fields.get("playlist_index"),
        "subscription_id": fields.get("subscription_id"),
        "options_json": json.dumps(fields.get("options") or {}),
    }
    cols = ", ".join(payload)
    qs = ", ".join("?" for _ in payload)
    with conn:
        cur = conn.execute(f"INSERT INTO jobs({cols}) VALUES ({qs})", tuple(payload.values()))
    return int(cur.lastrowid)


def update_job(job_id: int, **fields) -> None:
    if not fields:
        return
    conn = connect()
    sets = ", ".join(f"{k}=?" for k in fields)
    with conn:
        conn.execute(f"UPDATE jobs SET {sets} WHERE id=?", (*fields.values(), job_id))


def add_event(job_id: int | None, level: str, message: str) -> None:
    conn = connect()
    with conn:
        conn.execute(
            "INSERT INTO events(job_id, ts, level, message) VALUES (?,?,?,?)",
            (job_id, time.time(), level, message[:4000]),
        )
    # keep the table bounded
    with conn:
        conn.execute(
            "DELETE FROM events WHERE id < (SELECT MAX(id) FROM events) - 20000"
        )


def job_events(job_id: int, limit: int = 120) -> list[dict]:
    rows = connect().execute(
        "SELECT ts, level, message FROM events WHERE job_id=? ORDER BY id DESC LIMIT ?",
        (job_id, limit),
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


def recent_events(limit: int = 200) -> list[dict]:
    rows = connect().execute(
        "SELECT job_id, ts, level, message FROM events ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [dict(r) for r in reversed(rows)]


# ---------------------------------------------------------------- items


def add_item(info: dict) -> str:
    conn = connect()
    video_id = info.get("video_id") or "unknown"
    kind = info.get("kind") or "video"
    item_key = f"{video_id}:{kind}"
    with conn:
        conn.execute(
            "INSERT INTO items(item_key,video_id,title,uploader,duration,kind,ext,path,filesize,"
            "format_id,thumbnail,added_at,meta_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(item_key) DO UPDATE SET title=excluded.title, path=excluded.path, "
            "filesize=excluded.filesize, ext=excluded.ext, format_id=excluded.format_id, "
            "thumbnail=excluded.thumbnail, uploader=excluded.uploader, duration=excluded.duration, "
            "added_at=excluded.added_at",
            (
                item_key,
                video_id,
                info.get("title"),
                info.get("uploader"),
                info.get("duration"),
                kind,
                info.get("ext"),
                info.get("path"),
                info.get("filesize"),
                info.get("format_id"),
                info.get("thumbnail"),
                time.time(),
                json.dumps(info.get("meta") or {}, default=str)[:200_000],
            ),
        )
    return item_key


def list_items(limit: int = 500) -> list[dict]:
    rows = connect().execute(
        "SELECT item_key,video_id,title,uploader,duration,kind,ext,path,filesize,format_id,"
        "thumbnail,added_at FROM items ORDER BY added_at DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_item(item_key: str) -> dict | None:
    row = connect().execute("SELECT * FROM items WHERE item_key=?", (item_key,)).fetchone()
    return row_to_dict(row)


_ITEM_SORTS = {
    "newest": "added_at DESC",
    "oldest": "added_at ASC",
    "largest": "COALESCE(filesize, 0) DESC",
    "title": "title COLLATE NOCASE ASC",
    "channel": "uploader COLLATE NOCASE ASC, added_at DESC",
}


def query_items(
    q: str = "",
    kind: str = "",
    sort: str = "newest",
    limit: int = 60,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """Paged, filtered library read. The UI must never pull the whole library per poll."""
    where: list[str] = []
    params: list[object] = []
    text = (q or "").strip()
    if text:
        like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        where.append(
            "(title LIKE ? ESCAPE '\\' OR uploader LIKE ? ESCAPE '\\' OR video_id LIKE ? ESCAPE '\\')"
        )
        params += [like, like, like]
    if kind in ("video", "audio"):
        where.append("kind = ?")
        params.append(kind)
    clause = ("WHERE " + " AND ".join(where)) if where else ""
    order = _ITEM_SORTS.get(str(sort or ""), _ITEM_SORTS["newest"])
    limit = max(1, min(int(limit or 60), 500))
    offset = max(0, int(offset or 0))

    conn = connect()
    total = conn.execute(f"SELECT COUNT(*) AS n FROM items {clause}", params).fetchone()["n"]
    rows = conn.execute(
        "SELECT item_key,video_id,title,uploader,duration,kind,ext,path,filesize,format_id,"
        f"thumbnail,added_at FROM items {clause} ORDER BY {order} LIMIT ? OFFSET ?",
        (*params, limit, offset),
    ).fetchall()
    return [dict(row) for row in rows], total


def prune_events(days: float = 30.0) -> int:
    """Job logs are the biggest unbounded table; keep a window and drop the rest."""
    conn = connect()
    cutoff = time.time() - max(0.0, float(days)) * 86400
    with conn:
        cur = conn.execute("DELETE FROM events WHERE ts < ?", (cutoff,))
        removed = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return removed


def update_item_path(item_key: str, path: str, filesize: int | None) -> None:
    conn = connect()
    with conn:
        conn.execute(
            "UPDATE items SET path=?, filesize=? WHERE item_key=?", (path, filesize, item_key)
        )


def delete_item(item_key: str, remove_file: bool = False) -> dict | None:
    conn = connect()
    row = conn.execute("SELECT * FROM items WHERE item_key=?", (item_key,)).fetchone()
    if not row:
        return None
    item = dict(row)
    if remove_file and item.get("path"):
        try:
            os.remove(item["path"])
        except OSError:
            pass
    with conn:
        conn.execute("DELETE FROM items WHERE item_key=?", (item_key,))
    return item


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, OverflowError):
        return False


def recover_orphans() -> int:
    """Requeue jobs abandoned by a dead runner process (crash, restart, power loss).

    Ownership is a pid, so a second runner process (GUI + systemd timer) never steals
    a job that is genuinely still downloading somewhere else.
    """
    conn = connect()
    rows = conn.execute(
        "SELECT id, runner_pid, status FROM jobs WHERE status IN ('running','processing')"
    ).fetchall()
    orphaned = [row for row in rows if not pid_alive(row["runner_pid"])]
    with conn:
        for row in orphaned:
            conn.execute(
                "UPDATE jobs SET status='queued', progress=0, speed=NULL, eta=NULL, "
                "started_at=NULL, runner_pid=NULL WHERE id=?",
                (row["id"],),
            )
    for row in orphaned:
        add_event(row["id"], "warn", "runner died — job requeued")
    return len(orphaned)


def stats() -> dict:
    conn = connect()
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
    ).fetchall()
    counts = {r["status"]: r["n"] for r in rows}
    total = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(filesize),0) AS b FROM items"
    ).fetchone()
    return {
        "counts": counts,
        "jobs_total": sum(counts.values()),
        "library_count": total["n"],
        "library_bytes": total["b"],
    }
