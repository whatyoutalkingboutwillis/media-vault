"""Entry point: `python -m app` starts the GUI server."""

from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
import time
import webbrowser

from . import __version__, db, engine


def _try_bind(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
        return True


def _free_port(host: str, start: int, wait_port: bool = False) -> int:
    # On a self-restart the old process is still holding the port for a moment.
    deadline = time.time() + 20
    while wait_port and time.time() < deadline:
        if _try_bind(host, start):
            return start
        time.sleep(0.25)
    for port in range(start, start + 40):
        if _try_bind(host, port):
            return port
    raise SystemExit("no free port found")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="media-vault", description="Media Vault — downloader GUI")
    parser.add_argument("--host", default="127.0.0.1", help="bind host (default loopback only)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--token", default=None,
                        help="access token (auto-generated when binding beyond loopback)")
    parser.add_argument("--no-auth", action="store_true",
                        help="disable the token even on a non-loopback bind (not recommended)")
    parser.add_argument("--check", action="store_true", help="verify the install and exit")
    parser.add_argument("--wait-port", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)

    if args.version:
        print(f"Media Vault {__version__} · yt-dlp {engine.engine_version()} · ffmpeg {engine.ffmpeg_version()}")
        return 0

    if args.check:
        return doctor()

    import uvicorn

    from . import security

    db.init_db()
    token = security.configure(
        args.host, args.token, require_token=False if args.no_auth else None
    )
    os.environ["MEDIA_VAULT_BIND_HOST"] = args.host
    port = _free_port(args.host, args.port, wait_port=args.wait_port)
    suffix = f"?token={token}" if token else ""
    url = f"http://{'localhost' if args.host in ('0.0.0.0', '::') else args.host}:{port}/{suffix}"
    print(f"Media Vault {__version__} · engine {engine.engine_version()} · ffmpeg {engine.ffmpeg_version()}")
    print(f"Serving {url}  (Ctrl+C to quit)")
    if token:
        print("Access token required. Open the URL above once; the browser keeps a cookie.")
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print(
            "note: no graphical session in this environment — 'Play' cannot open a desktop "
            "player here; use 'Preview' (in-browser) instead."
        )
    if not args.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run("app.server:app", host=args.host, port=port, log_level="warning", access_log=False)
    return 0


def doctor() -> int:
    """`python -m app --check`: prove the install is actually runnable."""
    import importlib.util
    import shutil

    ok = True
    print(f"Media Vault {__version__}")
    print(f"  python    {sys.version.split()[0]}  ({sys.executable})")
    print(f"  yt-dlp    {engine.engine_version()}")
    print(f"  ffmpeg    {engine.ffmpeg_version() or 'MISSING'}")
    print(f"  js        {engine.js_runtime() or 'none (signatures may fail)'}")
    for module in ("fastapi", "uvicorn", "yt_dlp", "curl_cffi"):
        present = importlib.util.find_spec(module) is not None
        ok = ok and present
        print(f"  {module:<10}{'ok' if present else 'MISSING'}")
    for binary in ("ffmpeg",):
        present = shutil.which(binary) is not None
        ok = ok and present
        print(f"  {binary:<10}{'ok' if present else 'MISSING'}")
    data_dir = db.DATA_DIR
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        writable = os.access(data_dir, os.W_OK)
    except OSError:
        writable = False
    ok = ok and writable
    print(f"  data dir  {data_dir} {'ok' if writable else 'NOT WRITABLE'}")
    free = shutil.disk_usage(str(data_dir)).free if writable else 0
    print(f"  free      {free / 1024**3:.1f} GiB")
    print("OK" if ok else "PROBLEMS FOUND — run: ./.venv/bin/pip install -r requirements.txt")
    return 0 if ok else 1



if __name__ == "__main__":
    raise SystemExit(main())
