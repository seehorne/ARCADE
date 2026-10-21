#!/usr/bin/env bash
# Clone the TinyDB testbed at the pinned base commit. Not pip-installed: each
# workspace imports its own copy via PYTHONPATH.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
BASE=edff96a
DEST="$ROOT/bench/testbed/tinydb"

[ -d "$ROOT/.venv" ] || python3 -m venv "$ROOT/.venv"
"$ROOT/.venv/bin/pip" install -q -r "$ROOT/bench/requirements.txt"

if [ ! -d "$DEST/.git" ]; then
  git clone -q https://github.com/msiemens/tinydb.git "$DEST"
fi
git -C "$DEST" checkout -q -B main "$BASE"
git -C "$DEST" clean -fdxq

cd "$DEST" && PYTHONPATH="$DEST" "$ROOT/.venv/bin/python" -m pytest -q -p no:cacheprovider -o addopts= tests | tail -1
