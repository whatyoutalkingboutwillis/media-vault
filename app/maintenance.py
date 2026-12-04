"""Housekeeping: abandoned partial downloads are the one thing that silently eats a disk.

yt-dlp keeps `.part` fragments around so a retry can resume. That is the right default, but
failed/blocked downloads accumulate fast (dozens of 500 MB–1 GB fragments). This module prunes
them by age and is called on startup and from the CLI/API.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

DEFAULT_RETENTION_DAYS = 7.0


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
