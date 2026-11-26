#!/bin/sh
# nox-skill: youtube_stop
# description: Pause or stop the YouTube video that is playing in Chrome on the Mac mini.
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/youtube_play.py" stop
