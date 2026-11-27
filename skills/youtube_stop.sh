#!/bin/sh
# nox-skill: youtube_stop
# description: Pause the YouTube video playing in Chrome on the Mac mini (music_pause also does this).
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/youtube_play.py" stop
