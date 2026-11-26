#!/bin/sh
# nox-skill: smoker_status
# description: Report the GE indoor smoker's state, cook mode, target temperature, time, smoke level, and whether the controls are locked.
# side-effects: no
PY="${SMARTHQ_PYTHON:-$HOME/.config/hey-nox/smarthq-venv/bin/python}"
if [ ! -x "$PY" ]; then
  echo "I can't reach the smoker: the SmartHQ Python environment isn't set up."
  exit 1
fi
exec "$PY" "$(dirname "$0")/smoker.py" status
