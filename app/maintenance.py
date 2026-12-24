"""Housekeeping: abandoned partial downloads are the one thing that silently eats a disk.

yt-dlp keeps `.part` fragments around so a retry can resume. That is the right default, but
failed/blocked downloads accumulate fast (dozens of 500 MB–1 GB fragments). This module prunes
them by age and is called on startup and from the CLI/API.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

from . import db

DEFAULT_RETENTION_DAYS = 7.0

MEDIA_EXTS = {
    ".mkv", ".mp4", ".webm", ".mov", ".avi", ".m4v",
    ".mp3", ".m4a", ".opus", ".wav", ".flac", ".ogg",
}
AUDIO_EXTS = {".mp3", ".m4a", ".opus", ".wav", ".flac", ".ogg"}
ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")


def incomplete_dir(download_dir: str | os.PathLike) -> Path:
    return Path(os.path.expanduser(str(download_dir))) / ".incomplete"


def prune_incomplete(download_dir: str | os.PathLike, older_than_days: float = DEFAULT_RETENTION_DAYS) -> dict:
    """Delete partial files older than N days. Returns what was removed."""
    root = incomplete_dir(download_dir)
    if not root.is_dir():
        return {"removed": 0, "freed": 0, "dir": str(root)}

    cutoff = time.time() - max(0.0, float(older_than_days)) * 86400
    removed = 0
    freed = 0
    for path in root.rglob("*"):
        try:
            if not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mtime >= cutoff:
                continue
            freed += stat.st_size
            path.unlink()
            removed += 1
        except OSError:
            continue

    # tidy empty directories, deepest first
    directories = sorted(
        (p for p in root.rglob("*") if p.is_dir()), key=lambda p: len(p.parts), reverse=True
    )
    for directory in directories:
        try:
            if not any(directory.iterdir()):
                directory.rmdir()
        except OSError:
            continue
    return {"removed": removed, "freed": freed, "dir": str(root)}


def incomplete_size(download_dir: str | os.PathLike) -> int:
    root = incomplete_dir(download_dir)
    total = 0
    if root.is_dir():
        for path in root.rglob("*"):
            try:
                if path.is_file():
                    total += path.stat().st_size
            except OSError:
                continue
    return total


def _clean_title(path: Path) -> str:
    stem = ID_RE.sub("", path.stem)
    return stem.replace(".temp", "").strip(" ._-") or path.stem


def sweep_temp_siblings(path: str | os.PathLike) -> int:
    """Delete `.temp.<ext>` leftovers for the video that just finished downloading.

    yt-dlp merges streams through `<name>.temp.<ext>`; an interrupted or cancelled merge leaves it
    behind (249 MB next to a finished file, in practice). The finished file makes it dead weight,
    and only this video's leftovers are touched.
    """
    target = Path(path)
    match = ID_RE.search(target.name)
    if not match or not target.parent.is_dir():
        return 0
    removed = 0
    for candidate in target.parent.glob(f"*{match.group(1)}*.temp.*"):
        if candidate == target or not candidate.is_file():
            continue
        try:
            candidate.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def adopt_orphans(download_dir: str | os.PathLike, dry_run: bool = False) -> dict:
    """Register media files on disk that the library is missing, and clean yt-dlp leftovers.

    Two jobs:
    - adopt files the DB doesn't know about (playlist jobs, files copied in by hand);
    - delete `.temp.*` merge artefacts whenever the finished file for that video exists,
      even if the video was already in the library.
    """
    root = Path(os.path.expanduser(str(download_dir)))
    if not root.is_dir():
        return {"adopted": 0, "removed_temp": 0, "freed": 0, "repaired": 0, "dir": str(root)}

    existing = {
        row["item_key"]: row for row in db.connect().execute("SELECT * FROM items")
    }

    finals: dict[tuple[str, str], Path] = {}
    temps: list[Path] = []
    for path in root.rglob("*"):
        try:
            if not path.is_file() or path.suffix.lower() not in MEDIA_EXTS:
                continue
        except OSError:
            continue
        if ".temp." in path.name:
            temps.append(path)
            continue
        match = ID_RE.search(path.name)
        if not match:
            continue  # no id → can't attribute it safely
        vid = match.group(1)
        kind = "audio" if path.suffix.lower() in AUDIO_EXTS else "video"
        key = (vid, kind)
        current = finals.get(key)
        try:
            if current is None or path.stat().st_size > current.stat().st_size:
                finals[key] = path
        except OSError:
            continue

    adopted = 0
    repaired = 0
    for (vid, kind), path in finals.items():
        item_key = f"{vid}:{kind}"
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if item_key in existing:
            # keep the DB pointing at a file that actually exists (and at the better copy)
            row = existing[item_key]
            if row["path"] != str(path) and not Path(row["path"] or "").exists():
                if not dry_run:
                    db.update_item_path(item_key, str(path), size)
                repaired += 1
            continue
        if not dry_run:
            db.add_item(
                {
                    "video_id": vid,
                    "title": _clean_title(path),
                    "uploader": path.parent.name,
                    "kind": kind,
                    "ext": path.suffix.lstrip("."),
                    "path": str(path),
                    "filesize": size,
                    "meta": {"adopted": True},
                }
            )
            conn = db.connect()
            with conn:
                conn.execute(
                    "UPDATE jobs SET status='done', output_path=?, finished_at=?, progress=100, "
                    "error_class=NULL, error_message=NULL, error_hint=NULL "
                    "WHERE status IN ('queued','running','retry_wait','failed','needs_auth','cancelled') "
                    "AND (url LIKE ? OR video_id=?)",
                    (str(path), time.time(), f"%v={vid}%", vid),
                )
        adopted += 1

    have_video = {vid for (vid, _kind) in finals}
    removed = 0
    freed = 0
    for path in temps:
        match = ID_RE.search(path.name)
        if not match or match.group(1) not in have_video:
            continue  # keep temps with no finished sibling (still useful for resume)
        try:
            freed += path.stat().st_size
            if not dry_run:
                path.unlink()
            removed += 1
        except OSError:
            continue

    return {
        "adopted": adopted,
        "removed_temp": removed,
        "freed": freed,
        "repaired": repaired,
        "dir": str(root),
    }
