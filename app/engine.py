"""The yt-dlp integration: option building, client ladder, cancellation, diagnostics.

Nothing here parses stdout. Everything goes through the Python API.
"""

from __future__ import annotations

import glob
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from dataclasses import dataclass, field

from . import engine_version, ffmpeg_version, js_runtime
from .classify import Classification, classify
from .db import add_event

LATEST_CACHE_TTL = 1800
_latest_cache: dict[str, tuple[float, str]] = {}


# ------------------------------------------------------------------ utilities


def parse_ratelimit(value) -> int | None:
    """'5M' / '800K' / '1200000' -> bytes per second."""
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)):
        return int(value) or None
    text = str(value).strip().upper().replace("B/S", "").replace("/S", "")
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([KMGT]?)", text)
    if not m:
        return None
    mult = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}[m.group(2)]
    return int(float(m.group(1)) * mult) or None


def latest_engine_version(channel: str = "stable") -> str | None:
    """Upstream version from PyPI (stable or newest dev build). Cached 30 min."""
    now = time.time()
    cached = _latest_cache.get(channel)
    if cached and now - cached[0] < LATEST_CACHE_TTL:
        return cached[1]
    try:
        req = urllib.request.Request(
            "https://pypi.org/pypi/yt-dlp/json",
            headers={"User-Agent": "media-vault"},
        )
        data = json.load(urllib.request.urlopen(req, timeout=15))
        if channel == "nightly":
            versions = [v for v in data.get("releases", {}) if v]
            value = max(versions, key=_version_key) if versions else data["info"]["version"]
        else:
            value = data["info"]["version"]
        _latest_cache[channel] = (now, value)
        return value
    except Exception:
        return None


def _version_key(v: str):
    parts = re.split(r"[.\-+]", v)
    out = []
    for p in parts:
        out.append((0, int(p)) if p.isdigit() else (1, 0))
    return out


def update_engine(channel: str = "stable") -> dict:
    """Upgrade yt-dlp inside the app venv. Runs in a subprocess (module is loaded)."""
    cmd = [sys.executable, "-m", "pip", "install", "-q", "-U"]
    if channel == "nightly":
        cmd += ["--pre", "yt-dlp[default,curl-cffi]"]
    else:
        cmd += ["yt-dlp[default,curl-cffi]"]
    started = time.time()
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as exc:  # pragma: no cover
        return {"ok": False, "message": f"engine update failed: {exc}"}
    ok = proc.returncode == 0
    tail = (proc.stdout or "")[-1500:] + (proc.stderr or "")[-1500:]
    return {
        "ok": ok,
        "message": "Engine updated — restart the app to load the new build."
        if ok
        else f"Engine update failed (exit {proc.returncode}).",
        "detail": tail.strip(),
        "seconds": round(time.time() - started, 1),
        "channel": channel,
    }


# ------------------------------------------------------------------ logging


class JobLogger:
    """yt-dlp logger -> per-job event log. Cookie paths are never written."""

    def __init__(self, job_id: int | None):
        self.job_id = job_id
        self.lines: list[str] = []

    def _clean(self, msg: str) -> str:
        msg = str(msg)
        msg = re.sub(r"(cookies?[^\s:]*\s*(?:file|from)?\s*[:=]?\s*)\S+", r"\1<redacted>", msg, flags=re.I)
        return msg.replace("\r", " ").strip()[:1500]

    def debug(self, msg: str) -> None:
        cleaned = self._clean(msg)
        if cleaned.startswith("[debug] "):
            self._append("debug", cleaned[8:])

    def info(self, msg: str) -> None:
        self._append("info", self._clean(msg))

    def warning(self, msg: str) -> None:
        self._append("warn", self._clean(msg))

    def error(self, msg: str) -> None:
        self._append("error", self._clean(msg))

    def _append(self, level: str, msg: str) -> None:
        if not msg:
            return
        if msg in self.lines[-3:]:
            return
        self.lines.append(msg)
        if len(self.lines) > 400:
            self.lines = self.lines[-400:]
        add_event(self.job_id, level, msg)


# ------------------------------------------------------------------ options


def format_selector(kind: str, quality: str) -> str:
    if kind == "audio":
        return "bestaudio/best"
    if str(quality) in ("best", "0", "", "None"):
        return "bv*+ba/b"
    height = int(quality)
    return f"bv*[height<={height}]+ba/b[height<={height}]/b"


def _cookie_opts(settings: dict) -> dict:
    mode = settings.get("cookie_mode", "off")
    if mode == "browser":
        browser = str(settings.get("cookie_browser") or "firefox")
        profile = str(settings.get("cookie_profile") or "").strip() or None
        if profile:
            # An absolute path selects a specific profile — needed for Chrome Beta/Dev/Canary,
            # which live outside the stable browser dir yt-dlp knows about.
            profile = os.path.expanduser(profile)
        return {"cookiesfrombrowser": (browser, profile, None, None)}
    if mode == "file":
        path = os.path.expanduser(str(settings.get("cookie_file") or ""))
        if path and os.path.isfile(path):
            return {"cookiefile": path}
    return {}


AUDIO_FORMATS = {"mp3", "m4a", "opus", "wav", "flac"}


def _postprocessors(settings: dict, kind: str) -> list[dict]:
    """Same order yt-dlp's own CLI builds them in."""
    pps: list[dict] = []
    if kind == "audio":
        codec = str(settings.get("audio_format") or "mp3").lower()
        if codec not in AUDIO_FORMATS:
            codec = "mp3"
        pps.append(
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": codec,
                "preferredquality": str(settings.get("audio_quality") or "0"),
                "nopostoverwrites": False,
            }
        )
    if settings.get("sponsorblock"):
        pps.append({"key": "ModifyChapters", "remove_sponsor_segments": {"sponsor", "selfpromo"}})
    if settings.get("embed_metadata"):
        pps.append(
            {"key": "FFmpegMetadata", "add_metadata": True, "add_chapters": True}
        )
    if settings.get("embed_thumbnail"):
        # already_have_thumbnail=False → yt-dlp deletes the temp thumbnail after embedding
        pps.append({"key": "EmbedThumbnail", "already_have_thumbnail": False})
    return pps


def build_opts(
    *,
    kind: str,
    quality: str,
    settings: dict,
    hooks: dict | None = None,
    logger=None,
    client: str | None = "default",
    impersonate: str | None = None,
) -> dict:
    download_dir = os.path.expanduser(str(settings.get("download_dir") or "~/Videos/YouTube"))
    temp_dir = os.path.join(download_dir, ".incomplete")
    os.makedirs(download_dir, exist_ok=True)
    os.makedirs(temp_dir, exist_ok=True)

    opts: dict = {
        "quiet": True,
        "no_warnings": False,
        "noprogress": True,
        "verbose": bool(settings.get("verbose_logging")),
        "noplaylist": True,
        "ignoreerrors": False,
        "continuedl": True,
        "overwrites": False,
        "windowsfilenames": False,
        "restrictfilenames": bool(settings.get("restrict_filenames")),
        "trim_file_name": 180,
        "format": settings.get("format") or format_selector(kind, quality),
        "outtmpl": {"default": settings.get("output_template") or "%(title).150B [%(id)s].%(ext)s"},
        "paths": {"home": download_dir, "temp": temp_dir},
        "merge_output_format": "mp4/mkv",
        "postprocessors": _postprocessors(settings, kind),
        "writethumbnail": bool(settings.get("embed_thumbnail")),
        "retries": 10,
        "fragment_retries": 10,
        "extractor_retries": 3,
        "file_access_retries": 3,
        "socket_timeout": 30,
        "concurrent_fragment_downloads": max(1, min(8, int(settings.get("fragments") or 2))),
        "sleep_interval_requests": float(settings.get("sleep_requests") or 0),
        "mark_watched": False,
        "logger": logger,
        "progress_hooks": [hooks["progress"]] if hooks and hooks.get("progress") else [],
        "postprocessor_hooks": [hooks["postprocessor"]] if hooks and hooks.get("postprocessor") else [],
    }

    ratelimit = parse_ratelimit(settings.get("ratelimit"))
    if ratelimit:
        opts["ratelimit"] = ratelimit
    if settings.get("proxy"):
        opts["proxy"] = str(settings["proxy"])

    opts.update(_cookie_opts(settings))

    # --- anti-block stack -------------------------------------------------
    runtime = settings.get("js_runtime", "auto")
    if runtime == "auto":
        detected = js_runtime()
        if detected:
            opts["js_runtimes"] = {detected: {}}
    elif runtime not in ("off", "", None):
        opts["js_runtimes"] = {str(runtime): {}}

    if settings.get("remote_components"):
        # yt-dlp's own JS challenge solvers (nsig / PO token). Only fetched when needed.
        opts["remote_components"] = ["ejs:github"]

    if settings.get("download_archive"):
        opts["download_archive"] = str(settings["download_archive"])
        opts["overwrites"] = False

    if client and client != "none":
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}

    if impersonate:
        try:
            from yt_dlp.networking.impersonate import ImpersonateTarget

            opts["impersonate"] = ImpersonateTarget.from_str(str(impersonate).lower())
        except Exception:
            pass

    return opts


def client_ladder(settings: dict) -> list[dict]:
    """Ordered list of {client, impersonate} rungs to try before parking a job."""
    raw = str(settings.get("client_ladder") or "default")
    clients = [c.strip() for c in raw.split(",") if c.strip()] or ["default"]
    base_imp = (settings.get("impersonate") or "").strip() or None
    rungs = [{"client": c, "impersonate": base_imp} for c in clients]
    if settings.get("impersonate_fallback") and base_imp != "chrome":
        rungs.append({"client": "default", "impersonate": "chrome"})
    seen, out = set(), []
    for rung in rungs:
        key = (rung["client"], rung["impersonate"])
        if key not in seen:
            seen.add(key)
            out.append(rung)
    return out


# ------------------------------------------------------------------ run


@dataclass
class EngineResult:
    ok: bool
    info: dict | None = None
    path: str | None = None
    client_used: str | None = None
    error_class: str | None = None
    error_message: str | None = None
    hint: str | None = None
    rungs: list[dict] = field(default_factory=list)
    cancelled: bool = False

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "path": self.path,
            "client_used": self.client_used,
            "error_class": self.error_class,
            "error_message": self.error_message,
            "hint": self.hint,
            "rungs": self.rungs,
            "cancelled": self.cancelled,
        }


def _resolve_output(info: dict, download_dir: str) -> str | None:
    """The file that actually exists after postprocessing (not the mid-merge path)."""
    candidates: list[str] = []
    for key in ("filepath", "_filename"):
        value = info.get(key)
        if value:
            candidates.append(value)
    for rd in info.get("requested_downloads") or []:
        for key in ("filepath", "_filename"):
            if rd.get(key):
                candidates.append(rd[key])
    for key, value in (info.get("__files_to_move") or {}).items():
        candidates.append(key)
    for cand in candidates:
        if cand and os.path.isfile(cand) and not cand.endswith((".part", ".ytdl")):
            return cand
    vid = info.get("id")
    if vid:
        hits = [
            p
            for p in glob.glob(os.path.join(download_dir, "**", f"*[{vid}]*"), recursive=True)
            if os.path.isfile(p) and not p.endswith((".part", ".ytdl", ".json"))
            and not p.lower().endswith((".jpg", ".png", ".webp"))
        ]
        if hits:
            return max(hits, key=os.path.getmtime)
    return None


def download(
    *,
    job_id: int | None,
    url: str,
    kind: str,
    quality: str,
    settings: dict,
    cancel_event: threading.Event | None = None,
    on_progress=None,
    on_status=None,
) -> EngineResult:
    """Download one URL, walking the client ladder on bot-wall/extractor failures."""
    from yt_dlp import YoutubeDL
    from yt_dlp.utils import DownloadCancelled

    cancel_event = cancel_event or threading.Event()
    logger = JobLogger(job_id)
    download_dir = os.path.expanduser(str(settings.get("download_dir") or "~/Videos/YouTube"))
    ladder = client_ladder(settings)
    result = EngineResult(ok=False)
    last_error = "unknown error"
    last_class: Classification | None = None

    def progress_hook(d):
        if cancel_event.is_set():
            raise DownloadCancelled("cancelled by user")
        status = d.get("status")
        if status == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes") or 0
            frag_i, frag_n = d.get("fragment_index"), d.get("fragment_count")
            pct = None
            if total:
                pct = min(99.9, done / total * 100)
            elif frag_i and frag_n:
                pct = min(99.9, frag_i / frag_n * 100)
            info = d.get("info_dict") or {}
            if on_progress:
                on_progress(
                    {
                        "progress": pct,
                        "speed": d.get("speed"),
                        "eta": d.get("eta"),
                        "downloaded_bytes": done,
                        "total_bytes": total,
                        "title": info.get("title"),
                        "uploader": info.get("uploader") or info.get("channel"),
                        "duration": info.get("duration"),
                        "video_id": info.get("id"),
                        "thumbnail": info.get("thumbnail"),
                    }
                )
        elif status == "finished":
            if on_status:
                on_status("processing")
            if on_progress:
                on_progress({"progress": 100.0, "speed": None, "eta": 0})

    def pp_hook(d):
        if cancel_event.is_set():
            raise DownloadCancelled("cancelled by user")
        if d.get("status") == "started" and on_status:
            on_status("processing")

    hooks = {"progress": progress_hook, "postprocessor": pp_hook}

    for index, rung in enumerate(ladder):
        if cancel_event.is_set():
            result.cancelled = True
            result.error_class = "cancelled"
            result.error_message = "cancelled by user"
            result.hint = "Cancelled."
            return result

        opts = build_opts(
            kind=kind,
            quality=quality,
            settings=settings,
            hooks=hooks,
            logger=logger,
            client=rung["client"],
            impersonate=rung["impersonate"],
        )
        label = f"{rung['client']}" + (f" + impersonate {rung['impersonate']}" if rung["impersonate"] else "")
        rung_entry = {"rung": index + 1, "client": label}
        logger.info(f"[engine] attempting with player client: {label}")
        started = time.time()
        try:
            with YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            if not info:
                # yt-dlp returns None when it deliberately skips a video: most often the
                # download archive already contains it. That is not a failure.
                archived = any(
                    "recorded in the archive" in line.lower() or "has already been" in line.lower()
                    for line in logger.lines
                )
                if archived:
                    rung_entry.update({"ok": True, "skipped": True})
                    result.rungs.append(rung_entry)
                    result.ok = False
                    result.error_class = "skipped"
                    result.error_message = "already in the subscription archive"
                    result.hint = "Nothing to do — this video was downloaded before."
                    result.client_used = label
                    return result
                raise RuntimeError("extractor returned no information")
            path = _resolve_output(info, download_dir)
            rung_entry.update({"ok": True, "seconds": round(time.time() - started, 1)})
            result.rungs.append(rung_entry)
            result.ok = True
            result.info = info
            result.path = path
            result.client_used = label
            result.error_class = result.error_message = result.hint = None
            return result
        except BaseException as exc:  # noqa: BLE001 - yt-dlp raises many types
            message = str(exc).strip() or type(exc).__name__
            if cancel_event.is_set() or "cancelled by user" in message.lower():
                result.cancelled = True
                result.error_class = "cancelled"
                result.error_message = "cancelled by user"
                result.hint = "Cancelled."
                rung_entry.update({"ok": False, "error": "cancelled"})
                result.rungs.append(rung_entry)
                return result
            classification = classify(message)
            last_error, last_class = message, classification
            rung_entry.update(
                {
                    "ok": False,
                    "seconds": round(time.time() - started, 1),
                    "error_class": classification.error_class,
                    "error": message[:300],
                }
            )
            result.rungs.append(rung_entry)
            logger.warning(
                f"[engine] rung {index + 1}/{len(ladder)} failed "
                f"({classification.error_class}): {message[:300]}"
            )
            if not classification.advance_client:
                break
            if index + 1 < len(ladder):
                time.sleep(min(8, 2 + index * 2))

    assert last_class is not None
    result.error_class = last_class.error_class
    result.error_message = last_error[:2000]
    result.hint = last_class.hint
    return result


# ------------------------------------------------------------------ inspect


def probe(url: str, settings: dict) -> dict:
    """Metadata only, no download. Used by the capture box and playlist expansion."""
    from yt_dlp import YoutubeDL

    opts = build_opts(
        kind="video",
        quality=settings.get("video_quality", "1080"),
        settings=settings,
        client=(str(settings.get("client_ladder") or "default").split(",")[0] or "default"),
    )
    opts["postprocessors"] = []
    opts["writethumbnail"] = False
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    return _summarise(info)


def _summarise(info: dict) -> dict:
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        return {
            "type": "playlist",
            "title": info.get("title"),
            "count": info.get("playlist_count") or len(entries),
            "entries": [
                {
                    "id": e.get("id"),
                    "url": e.get("url") or e.get("webpage_url"),
                    "title": e.get("title"),
                    "duration": e.get("duration"),
                }
                for e in entries[:200]
            ],
        }
    formats = info.get("formats") or []
    heights = sorted({f.get("height") for f in formats if f.get("height")}, reverse=True)
    return {
        "type": "video",
        "id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "extractor": info.get("extractor_key"),
        "is_live": info.get("is_live"),
        "available_heights": heights[:12],
        "format_count": len(formats),
        "webpage_url": info.get("webpage_url"),
    }


def expand_playlist(url: str, settings: dict) -> list[dict]:
    """Cheap flat listing of a playlist/channel so each entry becomes its own job."""
    from yt_dlp import YoutubeDL

    opts = build_opts(
        kind="video",
        quality=settings.get("video_quality", "1080"),
        settings=settings,
        client=(str(settings.get("client_ladder") or "default").split(",")[0] or "default"),
    )
    opts.update({"extract_flat": "in_playlist", "postprocessors": [], "writethumbnail": False})
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") != "playlist":
        return [
            {
                "url": info.get("webpage_url") or url,
                "title": info.get("title"),
                "video_id": info.get("id"),
                "duration": info.get("duration"),
            }
        ]
    out = []
    limit = max(1, int(settings.get("playlist_limit") or 50))
    is_youtube = (
        "youtube" in str(info.get("extractor") or "").lower()
        or "youtube.com" in url
        or "youtu.be" in url
    )
    for index, entry in enumerate(info.get("entries") or [], start=1):
        if not entry:
            continue
        if len(out) >= limit:
            break
        vid = entry.get("id")
        entry_url = entry.get("url") or entry.get("webpage_url")
        if vid and is_youtube:
            # canonical watch URL: flat results sometimes carry the tab/channel URL instead
            entry_url = f"https://www.youtube.com/watch?v={vid}"
        elif entry_url and not str(entry_url).startswith("http") and vid:
            entry_url = f"https://www.youtube.com/watch?v={vid}"
        out.append(
            {
                "url": entry_url,
                "title": entry.get("title"),
                "video_id": vid,
                "duration": entry.get("duration"),
                "playlist_title": info.get("title"),
                "playlist_index": index,
            }
        )
    return out


def health() -> dict:
    current = engine_version()
    channel = "stable"
    latest = latest_engine_version(channel)
    return {
        "engine": current,
        "latest": latest,
        "stale": bool(latest and current not in ("not installed",) and current != latest),
        "ffmpeg": ffmpeg_version(),
        "js_runtime": js_runtime(),
        "node": js_runtime() == "node",
    }
