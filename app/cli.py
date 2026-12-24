"""Command line interface — scriptable fallback to the GUI, and the way to enqueue headlessly.

    ./run.sh --version
    ./.venv/bin/python -m app.cli download URL [--audio] [--quality 1080]
    ./.venv/bin/python -m app.cli add URL
    ./.venv/bin/python -m app.cli list
    ./.venv/bin/python -m app.cli logs 12
    ./.venv/bin/python -m app.cli engine --channel stable
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, db, engine
from .worker import _backoff  # noqa: F401  (kept for parity/inspection)


def _settings(**overrides) -> dict:
    settings = db.load_settings()
    settings.update({k: v for k, v in overrides.items() if v is not None})
    return settings


def cmd_download(args: argparse.Namespace) -> int:
    db.init_db()
    settings = _settings()
    kind = "audio" if args.audio else "video"
    if args.audio_format:
        settings["audio_format"] = args.audio_format
    last = [0.0]

    def on_progress(data: dict) -> None:
        now = time.time()
        if now - last[0] < 0.5:
            return
        last[0] = now
        pct = data.get("progress")
        speed = data.get("speed")
        line = f"\r{pct:5.1f}% " if pct is not None else "\r"
        if speed:
            line += f"{speed / 1048576:6.1f} MiB/s "
        sys.stdout.write(line + " " * 10)
        sys.stdout.flush()

    def on_status(status: str) -> None:
        sys.stdout.write(f"\r{status}…" + " " * 20 + "\n")
        sys.stdout.flush()

    result = engine.download(
        job_id=None,
        url=args.url,
        kind=kind,
        quality=str(args.quality),
        settings=settings,
        on_progress=on_progress,
        on_status=on_status,
    )
    print()
    if result.ok:
        print(f"done → {result.path} (client: {result.client_used})")
        return 0
    print(f"FAILED [{result.error_class}] {result.error_message}")
    if result.hint:
        print(f"hint: {result.hint}")
    for rung in result.rungs:
        print(f"  rung {rung['rung']} {rung['client']}: {'ok' if rung.get('ok') else rung.get('error_class')}")
    return 1


def cmd_add(args: argparse.Namespace) -> int:
    db.init_db()
    settings = _settings()
    kind = "audio" if args.audio else "video"
    urls = args.url if isinstance(args.url, list) else [args.url]
    created = 0
    for url in urls:
        if args.playlist:
            for entry in engine.expand_playlist(url, settings):
                if entry.get("url"):
                    db.create_job(
                        url=entry["url"],
                        kind=kind,
                        quality=str(args.quality),
                        max_attempts=int(settings.get("max_attempts") or 4),
                        playlist_title=entry.get("playlist_title"),
                        playlist_index=entry.get("playlist_index"),
                    )
                    created += 1
        else:
            db.create_job(
                url=url,
                kind=kind,
                quality=str(args.quality),
                max_attempts=int(settings.get("max_attempts") or 4),
            )
            created += 1
    print(f"queued {created} job(s) — start the GUI to run them (./run.sh)")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    db.init_db()
    jobs = db.list_jobs(limit=args.limit)
    if args.json:
        print(json.dumps(jobs, indent=2, default=str))
        return 0
    if not jobs:
        print("no jobs")
        return 0
    for job in jobs:
        pct = f"{job['progress']:5.1f}%" if job["progress"] is not None else "     "
        title = (job["title"] or job["url"])[:70]
        print(f"{job['id']:>4}  {job['status']:<10} {pct}  {job['kind']:<5} {title}")
        if job["error_class"]:
            print(f"      ↳ {job['error_class']}: {(job['error_message'] or '')[:140]}")
    return 0


def cmd_logs(args: argparse.Namespace) -> int:
    db.init_db()
    job = db.get_job(args.job_id)
    if not job:
        print(f"no such job: {args.job_id}", file=sys.stderr)
        return 1
    print(f"job {job['id']} · {job['status']} · attempts {job['attempts']}/{job['max_attempts']}")
    if job["output_path"]:
        print(f"output: {job['output_path']}")
    for event in db.job_events(args.job_id, limit=args.limit):
        stamp = time.strftime("%H:%M:%S", time.localtime(event["ts"]))
        print(f"{stamp} {event['level']:<5} {event['message']}")
    return 0


def cmd_engine(args: argparse.Namespace) -> int:
    db.init_db()
    if args.check or not args.update:
        health = engine.health()
        print(f"installed: {health['engine']}")
        print(f"upstream : {health['latest']}")
        print(f"ffmpeg   : {health['ffmpeg']}")
        print(f"js       : {health['js_runtime']}")
        print(f"stale    : {'YES — update it' if health['stale'] else 'no'}")
        return 0
    result = engine.update_engine(args.channel)
    print(result["message"])
    if result.get("detail"):
        print(result["detail"])
    return 0 if result["ok"] else 1


def cmd_probe(args: argparse.Namespace) -> int:
    db.init_db()
    settings = _settings()
    try:
        print(json.dumps(engine.probe(args.url, settings), indent=2, default=str))
        return 0
    except Exception as exc:
        print(f"probe failed: {exc}", file=sys.stderr)
        return 1


def cmd_serve(args: argparse.Namespace) -> int:
    from .__main__ import main as run_server

    argv = []
    if args.host:
        argv += ["--host", args.host]
    if args.port:
        argv += ["--port", str(args.port)]
    if args.no_browser:
        argv += ["--no-browser"]
    return run_server(argv)


# ------------------------------------------------------------------ subscriptions


def cmd_subs_list(args: argparse.Namespace) -> int:
    from . import subscriptions

    db.init_db()
    subs = subscriptions.list_subs()
    if args.json:
        print(json.dumps(subs, indent=2, default=str))
        return 0
    if not subs:
        print("no subscriptions")
        return 0
    for sub in subs:
        state = "paused" if not sub["enabled"] else (sub["last_status"] or "idle")
        print(
            f"{sub['id']:>3}  {state:<8} every {sub['interval_minutes'] // 60}h  "
            f"max {sub['max_new']}/run  {sub['kind']}/{sub['quality']}  {sub['name'] or sub['url']}"
        )
        if sub["last_message"]:
            print(f"      ↳ {sub['last_message']}")
        if sub["active_jobs"]:
            print(f"      ↳ {sub['active_jobs']} active job(s)")
    return 0


def cmd_subs_add(args: argparse.Namespace) -> int:
    from . import subscriptions

    db.init_db()
    sub_id = subscriptions.create_sub(
        url=args.url,
        name=args.name,
        kind=args.kind,
        quality=args.quality,
        interval_minutes=args.every,
        scan_limit=args.scan,
        max_new=args.max_new,
        min_duration=args.min_duration,
        max_duration=args.max_duration,
        skip_live=not args.allow_live,
        destination=args.destination,
        backfill=not args.new_only,
    )
    sub = subscriptions.get_sub(sub_id)
    print(
        f"subscription {sub_id} added: {sub['url']}\n"
        f"  every {sub['interval_minutes']} min · max {sub['max_new']} new/run · "
        f"quality {sub['quality']} · archive {sub['archive_path']}"
    )
    return 0


def cmd_subs_rm(args: argparse.Namespace) -> int:
    from . import subscriptions

    db.init_db()
    if not subscriptions.delete_sub(args.id):
        print(f"no such subscription: {args.id}", file=sys.stderr)
        return 1
    print(f"subscription {args.id} deleted")
    return 0


def cmd_subs_run(args: argparse.Namespace) -> int:
    from . import subscriptions

    db.init_db()
    summaries = subscriptions.run_due(wait=args.wait, force_ids=[args.id])
    for summary in summaries:
        print(json.dumps(summary, default=str))
    return 0 if all(s.get("ok") for s in summaries) else 1


def cmd_subs_due(args: argparse.Namespace) -> int:
    from . import subscriptions

    db.init_db()
    summaries = subscriptions.run_due(wait=args.wait, timeout=args.timeout)
    if not summaries:
        print("nothing due")
        return 0
    for summary in summaries:
        print(json.dumps(summary, default=str))
    return 0 if all(s.get("ok") for s in summaries) else 1


def cmd_subs_timer(args: argparse.Namespace) -> int:
    from . import subscriptions

    if args.action == "install":
        result = subscriptions.install_timer(args.every)
        print(("installed" if result["ok"] else "install failed") + f": {result['timer']}")
        if result.get("detail"):
            print(result["detail"])
        return 0 if result["ok"] else 1
    if args.action == "uninstall":
        result = subscriptions.uninstall_timer()
        print("removed: " + ", ".join(result["removed"]) if result["removed"] else "timer not installed")
        return 0
    status = subscriptions.timer_status()
    print(f"installed: {status['installed']} · enabled: {status['enabled'] or 'no'}")
    if status["list"]:
        print(status["list"])
    return 0


def cmd_install_desktop(args: argparse.Namespace) -> int:
    """Write a .desktop entry with this checkout's real paths (portable, no hardcoding)."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    launcher = root / "run.sh"
    icon = root / "app" / "web" / "favicon.svg"
    if not os.access(launcher, os.X_OK):
        os.chmod(launcher, 0o755)
    target_dir = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "applications"
    target_dir.mkdir(parents=True, exist_ok=True)
    entry = target_dir / "media-vault.desktop"
    entry.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.1\n"
        "Name=Media Vault\n"
        "GenericName=Video & Audio Downloader\n"
        "Comment=Queue YouTube videos and audio with a resilient yt-dlp engine\n"
        f"Exec={launcher}\n"
        f"Path={root}\n"
        f"Icon={icon}\n"
        "Terminal=true\n"
        "Categories=AudioVideo;Network;\n"
        "Keywords=youtube;download;video;audio;mp3;\n"
        "StartupNotify=true\n",
        encoding="utf-8",
    )
    subprocess.run(["update-desktop-database", str(target_dir)], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(f"installed desktop entry: {entry}")
    return 0


def cmd_install_service(args: argparse.Namespace) -> int:
    """Install Media Vault as a systemd *user* service so it survives logout and restarts on crash."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    python = root / ".venv" / "bin" / "python"
    if not python.exists():
        python = Path(sys.executable)
    host = args.host or "127.0.0.1"
    port = args.port or 8765

    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    unit_dir = config_home / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "media-vault.service"
    unit.write_text(
        "[Unit]\n"
        "Description=Media Vault downloader\n"
        "After=network-online.target\n"
        "Wants=network-online.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={root}\n"
        f"ExecStart={python} -m app --host {host} --port {port} --no-browser\n"
        "Restart=on-failure\n"
        "RestartSec=3\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "\n"
        "[Install]\n"
        "WantedBy=default.target\n",
        encoding="utf-8",
    )

    # Play needs a graphical session; systemd --user doesn't inherit DISPLAY on its own,
    # so re-import it at login and restart the service with it.
    autostart = config_home / "autostart"
    autostart.mkdir(parents=True, exist_ok=True)
    (autostart / "media-vault-env.desktop").write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Media Vault (session environment)\n"
        "Comment=Give the Media Vault service access to the graphical session\n"
        'Exec=sh -c "systemctl --user import-environment DISPLAY WAYLAND_DISPLAY; '
        'systemctl --user restart media-vault.service"\n'
        "Terminal=false\n"
        "NoDisplay=true\n"
        "X-GNOME-Autostart-enabled=true\n",
        encoding="utf-8",
    )

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    proc = subprocess.run(
        ["systemctl", "--user", "enable", "--now", "media-vault.service"],
        capture_output=True, text=True,
    )
    ok = proc.returncode == 0
    print(("service installed and started" if ok else "service install failed") + f": {unit}")
    if proc.stderr.strip():
        print(proc.stderr.strip()[-400:])
    print(f"  port {port} · autostart helper: {autostart / 'media-vault-env.desktop'}")
    print("  status: systemctl --user status media-vault")
    return 0 if ok else 1


def cmd_remove_service(args: argparse.Namespace) -> int:
    from pathlib import Path

    config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
    subprocess.run(["systemctl", "--user", "disable", "--now", "media-vault.service"], check=False)
    removed = []
    for path in (config_home / "systemd" / "user" / "media-vault.service",
                 config_home / "autostart" / "media-vault-env.desktop"):
        if path.is_file():
            path.unlink()
            removed.append(str(path))
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    print("removed: " + (", ".join(removed) if removed else "nothing installed"))
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    from . import maintenance

    db.init_db()
    settings = db.load_settings()
    result = maintenance.prune_incomplete(str(settings.get("download_dir") or ""), args.days)
    print(
        f"removed {result['removed']} partial file(s), freed "
        f"{result['freed'] / 1048576:.0f} MiB from {result['dir']}"
    )
    if args.logs:
        dropped = db.prune_events(days=args.logs)
        print(f"removed {dropped} log line(s) older than {args.logs:g} days")
    return 0


def cmd_adopt(args: argparse.Namespace) -> int:
    from . import maintenance

    db.init_db()
    settings = db.load_settings()
    result = maintenance.adopt_orphans(str(settings.get("download_dir") or ""), dry_run=args.dry_run)
    print(
        f"{'would adopt' if args.dry_run else 'adopted'} {result['adopted']} file(s); "
        f"removed {result['removed_temp']} temp duplicate(s), "
        f"freed {result['freed'] / 1048576:.0f} MiB"
    )
    return 0


def cmd_extension(args: argparse.Namespace) -> int:
    """Write the extension's local config (base URL + API token) and print load instructions."""
    from . import security

    token = security.load_or_create_token()
    base = f"http://127.0.0.1:{args.port}"
    folder = Path(__file__).resolve().parent.parent / "extension"
    if not folder.is_dir():
        print(f"extension folder not found: {folder}")
        return 1
    config_path = folder / "config.js"
    config_path.write_text(
        "// Generated by `media-vault extension` — contains a local API token, gitignored.\n"
        f'export const MV_BASE = "{base}";\n'
        f'export const MV_TOKEN = "{token}";\n',
        encoding="utf-8",
    )
    os.chmod(config_path, 0o600)
    print(f"wrote {config_path} (mode 0600)")
    print("\nLoad it once in Chrome:")
    print("  1. open chrome://extensions")
    print("  2. enable Developer mode (top right)")
    print("  3. Load unpacked →", folder)
    print("\nThen open any YouTube video: the Download menu sits next to Like/Share.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="media-vault", description="Media Vault downloader CLI")
    parser.add_argument("--version", action="store_true")
    sub = parser.add_subparsers(dest="command")

    dl = sub.add_parser("download", help="download one URL in the foreground")
    dl.add_argument("url")
    dl.add_argument("--audio", action="store_true")
    dl.add_argument("--quality", default="1080")
    dl.add_argument("--audio-format", default=None)
    dl.set_defaults(func=cmd_download)

    add = sub.add_parser("add", help="queue URLs for the GUI runner")
    add.add_argument("url", nargs="+")
    add.add_argument("--audio", action="store_true")
    add.add_argument("--quality", default="1080")
    add.add_argument("--playlist", action="store_true")
    add.set_defaults(func=cmd_add)

    lst = sub.add_parser("list", help="show the queue")
    lst.add_argument("--limit", type=int, default=50)
    lst.add_argument("--json", action="store_true")
    lst.set_defaults(func=cmd_list)

    logs = sub.add_parser("logs", help="show a job's log")
    logs.add_argument("job_id", type=int)
    logs.add_argument("--limit", type=int, default=120)
    logs.set_defaults(func=cmd_logs)

    eng = sub.add_parser("engine", help="show or update the yt-dlp engine")
    eng.add_argument("--check", action="store_true")
    eng.add_argument("--update", action="store_true")
    eng.add_argument("--channel", default="stable", choices=["stable", "nightly"])
    eng.set_defaults(func=cmd_engine)

    probe = sub.add_parser("probe", help="metadata only (no download)")
    probe.add_argument("url")
    probe.set_defaults(func=cmd_probe)

    serve = sub.add_parser("serve", help="start the GUI server")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--no-browser", action="store_true")
    serve.set_defaults(func=cmd_serve)

    subs = sub.add_parser("subs", help="manage subscriptions")
    subs_sub = subs.add_subparsers(dest="subs_action", required=True)

    subs_list = subs_sub.add_parser("list", help="show subscriptions")
    subs_list.add_argument("--json", action="store_true")
    subs_list.set_defaults(func=cmd_subs_list)

    subs_add = subs_sub.add_parser("add", help="add a channel/playlist subscription")
    subs_add.add_argument("url")
    subs_add.add_argument("--name", default="")
    subs_add.add_argument("--kind", choices=["video", "audio"], default="video")
    subs_add.add_argument("--quality", default="1080")
    subs_add.add_argument("--every", type=int, default=360, help="minutes between runs")
    subs_add.add_argument("--max-new", type=int, default=10, help="max new downloads per run")
    subs_add.add_argument("--scan", type=int, default=500, help="entries to scan per run")
    subs_add.add_argument("--min-duration", type=int, default=0)
    subs_add.add_argument("--max-duration", type=int, default=0)
    subs_add.add_argument("--destination", default="")
    subs_add.add_argument("--allow-live", action="store_true")
    subs_add.add_argument("--new-only", action="store_true",
                          help="only new uploads; do not backfill the existing catalogue")
    subs_add.set_defaults(func=cmd_subs_add)

    subs_rm = subs_sub.add_parser("rm", help="delete a subscription")
    subs_rm.add_argument("id", type=int)
    subs_rm.set_defaults(func=cmd_subs_rm)

    subs_run = subs_sub.add_parser("run", help="run a subscription now")
    subs_run.add_argument("id", type=int)
    subs_run.add_argument("--wait", action="store_true")
    subs_run.set_defaults(func=cmd_subs_run)

    subs_due = subs_sub.add_parser("run-due", help="run everything that is due")
    subs_due.add_argument("--wait", action="store_true")
    subs_due.add_argument("--timeout", type=float, default=3600)
    subs_due.set_defaults(func=cmd_subs_due)

    subs_timer = subs_sub.add_parser("timer", help="install/inspect/uninstall the systemd timer")
    subs_timer.add_argument("action", choices=["install", "status", "uninstall"])
    subs_timer.add_argument("--every", type=int, default=30, help="timer interval in minutes")
    subs_timer.set_defaults(func=cmd_subs_timer)

    desktop = sub.add_parser("install-desktop", help="install the desktop menu entry")
    desktop.set_defaults(func=cmd_install_desktop)

    service = sub.add_parser("install-service", help="run Media Vault as a systemd user service")
    service.add_argument("--host", default=None)
    service.add_argument("--port", type=int, default=None)
    service.set_defaults(func=cmd_install_service)

    unservice = sub.add_parser("remove-service", help="remove the systemd user service")
    unservice.set_defaults(func=cmd_remove_service)

    prune = sub.add_parser("prune", help="delete abandoned partial downloads")
    prune.add_argument("--days", type=float, default=7.0, help="keep partials newer than this")
    prune.add_argument("--logs", type=float, default=0, help="also drop log lines older than N days")
    prune.set_defaults(func=cmd_prune)

    adopt = sub.add_parser("adopt", help="register media files on disk that are missing from the library")
    adopt.add_argument("--dry-run", action="store_true")
    adopt.set_defaults(func=cmd_adopt)

    extension = sub.add_parser("extension", help="write the browser-extension config (token + URL)")
    extension.add_argument("--port", type=int, default=8765)
    extension.set_defaults(func=cmd_extension)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.version or not getattr(args, "command", None):
        print(f"Media Vault {__version__} · yt-dlp {engine.engine_version()} · ffmpeg {engine.ffmpeg_version()}")
        if not getattr(args, "command", None):
            parser.print_help()
        return 0
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
