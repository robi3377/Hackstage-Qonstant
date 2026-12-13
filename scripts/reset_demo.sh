#!/usr/bin/env bash
# Reset Afterglow to a clean demo state, in one command.
#
#   ./scripts/reset_demo.sh            asks before deleting (Windows: run it from Git Bash)
#   ./scripts/reset_demo.sh --yes      no question (for scripts)
#   ./scripts/reset_demo.sh --mock     analyze the demo clips offline (AFTERGLOW_SCAN_MODE=mock),
#                                      whatever .env says
#   ./scripts/reset_demo.sh --quick    3 synthetic clips instead of 10
#   ./scripts/reset_demo.sh --force    skip the "is the server running?" check
#
# Steps: 1. wipe the data folder (database, uploads, chunks, frames, renders, blurred, ingest, synthetic)
#        2. create an empty database                       (python -m app.db)
#        3. seed: 30 simulated fans, ~90 simulated clips,
#           synthetic videos through the real pipeline      (python -m app.seed)
#        4. ingest assets/clips (AI-generated demo videos)
#           through the fan upload API                     (python scripts/ingest_assets.py)
# Stop the server first: it keeps the database open. Start it again with scripts/run.sh.
# The data folder is AFTERGLOW_DATA_DIR (from the environment or .env), default data/.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
YES=0; FORCE=0; QUICK=0; MOCK=0
for arg in "$@"; do
  case "$arg" in
    -y|--yes) YES=1 ;;
    --force) FORCE=1 ;;
    --quick) QUICK=1 ;;
    --mock) MOCK=1 ;;
    -h|--help) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $arg (see --help)" >&2; exit 2 ;;
  esac
done

# --- Python: the project's virtualenv (scripts/run.sh creates it), else python3/python 3.11+ ---
VENV="${AFTERGLOW_VENV:-$ROOT/.venv}"
PY=""
if [ -x "$VENV/bin/python" ]; then PY="$VENV/bin/python"
elif [ -x "$VENV/Scripts/python.exe" ]; then PY="$VENV/Scripts/python.exe"
else
  for cand in python3 python; do
    if command -v "$cand" >/dev/null 2>&1 &&
       "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
      PY="$cand"; break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "error: Python 3.11+ not found. Run scripts/run.sh once to set up the virtualenv." >&2
  exit 1
fi
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "error: ffmpeg/ffprobe not found: the demo videos cannot be made or analyzed." >&2
  exit 1
fi
if [ "$MOCK" = "1" ]; then export AFTERGLOW_SCAN_MODE=mock; fi

cd "$ROOT/backend"
if ! DATA_DIR="$("$PY" -c 'from app import config; print(config.settings.data_dir)')" ||
   ! SCAN_MODE="$("$PY" -c 'from app import config; print(config.settings.scan_mode)')"; then
  echo "error: could not read the settings (is the virtualenv complete? run scripts/run.sh)" >&2
  exit 1
fi
PORT="${AFTERGLOW_PORT:-8000}"

# --- Safety checks ------------------------------------------------------------
if [ "$FORCE" != "1" ] && "$PY" - "$PORT" <<'PY'
import sys, urllib.request
try:
    urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/health", timeout=2)
except Exception:
    sys.exit(1)
PY
then
  echo "error: an Afterglow server answers on port $PORT. Stop it first (it keeps the database open)," >&2
  echo "       then run this again and start the server with scripts/run.sh. (--force skips this check)" >&2
  exit 1
fi

if ! "$PY" - "$DATA_DIR" "$ROOT" <<'PY'
import sys
from pathlib import Path
data, root = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
known = {"afterglow.db", "afterglow.db-wal", "afterglow.db-shm", "afterglow.db-journal", "uploads", "chunks",
         "frames", "renders", "ingest", "synthetic", "blurred", "c2pa", ".gitkeep"}
if data in (Path(data.anchor), Path.home().resolve(), root) or len(data.parts) < 3:
    print(f"error: refusing to wipe {data}: that is not a data folder", file=sys.stderr); sys.exit(1)
if data.exists():
    names = {p.name for p in data.iterdir()}
    if names and "afterglow.db" not in names and not names <= known:
        print(f"error: {data} does not look like an Afterglow data folder (no afterglow.db; it has "
              f"{', '.join(sorted(names)[:5])}). Nothing was deleted.", file=sys.stderr); sys.exit(1)
PY
then
  exit 1
fi

echo "Data folder:  $DATA_DIR"
echo "Moment Scan:  $SCAN_MODE$([ "$SCAN_MODE" = "claude" ] && echo " (every demo video is sent to Claude: frames + numbers only; use --mock to stay offline)")"
if [ "$YES" != "1" ]; then
  if [ ! -t 0 ]; then
    echo "error: not a terminal; pass --yes to confirm deleting everything in $DATA_DIR." >&2
    exit 1
  fi
  read -r -p "Delete everything in this folder and rebuild the demo? [y/N] " answer
  case "$answer" in y|Y|yes|YES) ;; *) echo "Nothing changed."; exit 0 ;; esac
fi

# --- 1. Wipe ------------------------------------------------------------------
echo "1/4 Wiping $DATA_DIR"
"$PY" - "$DATA_DIR" <<'PY'
import shutil, sys
from pathlib import Path
data = Path(sys.argv[1])
data.mkdir(parents=True, exist_ok=True)
for p in data.iterdir():
    if p.name == ".gitkeep":
        continue
    if p.is_dir() and not p.is_symlink():
        shutil.rmtree(p)
    else:
        p.unlink()
PY

# --- 2-4. Database, seed, ingest ------------------------------------------------
echo "2/4 Creating the database"
"$PY" -m app.db

echo "3/4 Seeding simulated fans and clips"
SYNTH=10
if [ "$QUICK" = "1" ]; then SYNTH=3; fi
SEED_OK=1
"$PY" -m app.seed --synthetic "$SYNTH" || SEED_OK=0

echo "4/4 Ingesting the AI-generated demo videos (assets/clips)"
INGEST_OK=1
"$PY" "$ROOT/scripts/ingest_assets.py" || INGEST_OK=0

echo
if [ "$SEED_OK" = "1" ] && [ "$INGEST_OK" = "1" ]; then
  echo "Demo ready. Start the server with scripts/run.sh, then open http://localhost:$PORT/app/ (fan page)"
  echo "and http://localhost:$PORT/app/dashboard.html (dashboards). Check the loop: python scripts/smoke_flow.py"
else
  [ "$SEED_OK" = "1" ] || echo "warning: the seed reported problems (see above)." >&2
  [ "$INGEST_OK" = "1" ] || echo "warning: the ingest reported problems (see above)." >&2
  exit 1
fi
