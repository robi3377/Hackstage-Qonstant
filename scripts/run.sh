#!/usr/bin/env bash
# Start Afterglow: install dependencies, initialize the database, run the server.
#
#   ./scripts/run.sh            (Windows: run it from Git Bash)
#
# Optional environment variables:
#   AFTERGLOW_PORT=8000         port to listen on
#   AFTERGLOW_HOST=0.0.0.0      interface (0.0.0.0 = reachable from phones on the same Wi-Fi)
#   AFTERGLOW_VENV=.venv        where the virtualenv lives
#   AFTERGLOW_NO_VENV=1         use the current Python instead of a virtualenv
#   AFTERGLOW_RELOAD=1          restart automatically when the code changes
# App settings (scan mode, model, API key) come from .env; see .env.example.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

HOST="${AFTERGLOW_HOST:-0.0.0.0}"
PORT="${AFTERGLOW_PORT:-8000}"
REQ="$ROOT/backend/requirements.txt"

# --- Python 3.11+ ----------------------------------------------------------
PY=""
for cand in python3 python; do
  if command -v "$cand" >/dev/null 2>&1 &&
     "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    PY="$cand"
    break
  fi
done
if [ -z "$PY" ]; then
  echo "error: Python 3.11 or newer was not found on PATH." >&2
  exit 1
fi

# --- Dependencies ----------------------------------------------------------
if [ "${AFTERGLOW_NO_VENV:-0}" = "1" ]; then
  VPY="$PY"
  echo "Installing dependencies into $("$VPY" -c 'import sys; print(sys.prefix)')"
  "$VPY" -m pip install -q -r "$REQ"
else
  VENV="${AFTERGLOW_VENV:-$ROOT/.venv}"
  if [ ! -d "$VENV" ]; then
    echo "Creating virtualenv in $VENV"
    "$PY" -m venv "$VENV"
  fi
  if [ -x "$VENV/bin/python" ]; then VPY="$VENV/bin/python"; else VPY="$VENV/Scripts/python.exe"; fi
  STAMP="$VENV/.afterglow-requirements-installed"
  if [ ! -f "$STAMP" ] || [ "$REQ" -nt "$STAMP" ]; then
    echo "Installing dependencies into $VENV"
    "$VPY" -m pip install -q --disable-pip-version-check -r "$REQ"
    touch "$STAMP"
  fi
fi

# --- Checks ----------------------------------------------------------------
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "warning: ffmpeg/ffprobe not found. Video features will not work." >&2
  echo "         Windows: choco install ffmpeg | macOS: brew install ffmpeg | Linux: sudo apt install ffmpeg" >&2
fi
if [ ! -f "$ROOT/.env" ]; then
  echo "note: no .env file, using defaults (AFTERGLOW_SCAN_MODE=mock). See .env.example."
fi

# --- Database --------------------------------------------------------------
cd "$ROOT/backend"
"$VPY" -m app.db

# --- Server ----------------------------------------------------------------
RELOAD=""
if [ "${AFTERGLOW_RELOAD:-0}" = "1" ]; then RELOAD="--reload"; fi
export AFTERGLOW_WARMUP="${AFTERGLOW_WARMUP:-1}"     # compute the matcher simulation at start, not on the first page load
echo "Afterglow:  http://localhost:$PORT/app/    API docs: http://localhost:$PORT/docs"
echo "On a phone (same Wi-Fi): http://<this computer's LAN IP>:$PORT/app/"
exec "$VPY" -m uvicorn app.main:app --host "$HOST" --port "$PORT" $RELOAD
