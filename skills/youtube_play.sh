#!/bin/sh
# nox-skill: youtube_play
# description: Play a video on YouTube in Chrome on the Mac mini. Only for explicit video requests; music goes to music_play.
# args: query:str Song, artist or video to play, or a YouTube URL
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/youtube_play.py" play
