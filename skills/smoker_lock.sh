#!/bin/sh
# nox-skill: smoker_lock
# description: Lock or unlock the GE indoor smoker's control panel. Says so plainly if the smoker rejects the command, for example while it's cooking.
# args: lock:bool true to lock the controls, false to unlock
# side-effects: yes
PY="${SMARTHQ_PYTHON:-$HOME/.config/hey-nox/smarthq-venv/bin/python}"
if [ ! -x "$PY" ]; then
  echo "I can't reach the smoker: the SmartHQ Python environment isn't set up."
  exit 1
fi
exec "$PY" "$(dirname "$0")/smoker.py" set
