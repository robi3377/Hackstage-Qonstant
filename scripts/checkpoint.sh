#!/usr/bin/env bash
# Copy the project to ../afterglow-checkpoints/stage-<N>/ and print the path.
#
#   ./scripts/checkpoint.sh 0
#   ./scripts/checkpoint.sh 5a      (a stage number, optionally with one letter for a part)
#   ./scripts/checkpoint.sh ui-fix-1   (or a named round: lowercase letters, digits and dashes)
#
# Excluded: data/ (runtime state), cache folders (__pycache__, .pytest_cache, ...),
# the virtualenv (.venv) and .env (it can hold the API key).
# An existing checkpoint for the same stage is replaced.
set -euo pipefail

if [ $# -ne 1 ] || ! [[ "$1" =~ ^[0-9]+[a-z]?$ || "$1" =~ ^[a-z][a-z0-9]*(-[a-z0-9]+)*$ ]]; then
  echo "usage: scripts/checkpoint.sh <stage-number>[a-z] | <round-name>" >&2
  exit 2
fi
STAGE="$1"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="$(dirname "$ROOT")/afterglow-checkpoints"
DEST="$BASE/stage-$STAGE"

mkdir -p "$BASE"
if [ -e "$DEST" ]; then
  echo "Replacing existing checkpoint: $DEST"
  rm -rf "$DEST"
fi
mkdir -p "$DEST"

tar -C "$ROOT" \
  --exclude='./data' \
  --exclude='./.venv' \
  --exclude='./.env' \
  --exclude='__pycache__' \
  --exclude='*.pyc' \
  --exclude='.pytest_cache' \
  --exclude='.mypy_cache' \
  --exclude='.ruff_cache' \
  --exclude='node_modules' \
  -cf - . | tar -C "$DEST" -xf -

FILES="$(find "$DEST" -type f | wc -l | tr -d ' ')"
if command -v cygpath >/dev/null 2>&1; then
  echo "Checkpoint stage-$STAGE ($FILES files): $(cygpath -w "$DEST")"
else
  echo "Checkpoint stage-$STAGE ($FILES files): $DEST"
fi
