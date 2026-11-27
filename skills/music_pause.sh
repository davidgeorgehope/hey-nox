#!/bin/sh
# nox-skill: music_pause
# description: Pause or stop the music that is playing (Apple Music, or the YouTube fallback).
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/music.py" pause
