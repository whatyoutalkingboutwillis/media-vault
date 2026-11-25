#!/usr/bin/env bash
# Media Vault launcher — starts the local GUI server and opens it in the browser.
# Self-healing: a venv that lost a dependency (or was never made) is repaired on launch.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"

PY=./.venv/bin/python

if [[ ! -x "$PY" ]]; then
  echo "Creating virtualenv…"
  python3 -m venv .venv
  "$PY" -m pip install -q -U pip wheel
fi

# Cheap import probe: catches a stripped or half-installed venv before it becomes a 500.
if ! "$PY" -c 'import importlib.util,sys; sys.exit(1 if [m for m in ("fastapi","uvicorn","yt_dlp") if importlib.util.find_spec(m) is None] else 0)' >/dev/null 2>&1; then
  echo "Repairing Python dependencies…"
  "$PY" -m pip install -q -r requirements.txt
fi

# Single instance: launching again just focuses the running app instead of binding 8766.
# Explicit commands (--version/--check/--help/--port/--host) must still run normally.
skip_instance_check=0
for arg in "$@"; do
  case "$arg" in
    --version|--check|-h|--help|--host|--port) skip_instance_check=1 ;;
  esac
done
if [[ $skip_instance_check -eq 0 ]] && curl -s -o /dev/null --max-time 1 http://127.0.0.1:8765/api/health; then
  echo "Media Vault is already running — opening http://127.0.0.1:8765/"
  command -v xdg-open >/dev/null && xdg-open http://127.0.0.1:8765/ >/dev/null 2>&1 || true
  exit 0
fi

exec "$PY" -m app "$@"
