#!/bin/sh
# nox-skill: music_resume
# description: Resume the music in Apple Music after a pause.
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/music.py" resume
