"""Package metadata and runtime probes for the downloader app."""

from __future__ import annotations

import functools
import shutil
import subprocess
import sys
from pathlib import Path

__version__ = "1.1.0"

APP_NAME = "youtube-downloader"
APP_TITLE = "Media Vault"


@functools.lru_cache(maxsize=1)
def engine_version() -> str:
    """Version of the yt-dlp engine this app is actually running against."""
    try:
        from yt_dlp.version import __version__ as v

        return v
    except Exception:  # pragma: no cover - engine missing/broken
        return "not installed"


def venv_python() -> str:
    """Interpreter that has the engine installed (the app venv)."""
    candidate = Path(sys.executable)
    return str(candidate)


@functools.lru_cache(maxsize=1)
def ffmpeg_version() -> str | None:
    exe = shutil.which("ffmpeg")
    if not exe:
        return None
    try:
        out = subprocess.run(
            [exe, "-version"], capture_output=True, text=True, timeout=10
        ).stdout
        return out.splitlines()[0].split()[2] if out else "unknown"
    except Exception:
        return None


@functools.lru_cache(maxsize=1)
def js_runtime() -> str | None:
    """Highest-priority available JS runtime (deno > node)."""
    for name in ("deno", "node", "bun", "quickjs"):
        if shutil.which(name):
            return name
    return None
