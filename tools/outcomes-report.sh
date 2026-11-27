#!/bin/sh
# Print hey-nox failures since a time: tools/outcomes-report.sh ["2026-11-27 13:00" | 13:00 | 2h] [--all]
# Reads ~/.local/state/hey-nox/outcomes.jsonl (or $HEYNOX_OUTCOMES).
cd "$(dirname "$0")/.." || exit 1
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
if [ -n "$1" ] && [ "$1" != "--all" ]; then since="$1"; shift; exec "$PY" -m heynox.outcomes report --since "$since" "$@"; fi
exec "$PY" -m heynox.outcomes report "$@"
