#!/bin/sh
# nox-skill: youtube_play
# description: Play a song, artist or video on YouTube: opens the best match in Chrome on the Mac mini and checks that it is really playing.
# args: query:str Song, artist or video to play, or a YouTube URL
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/youtube_play.py" play
