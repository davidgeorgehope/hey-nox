#!/bin/sh
# nox-skill: music_next
# description: Skip to the next song in Apple Music.
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/music.py" next
