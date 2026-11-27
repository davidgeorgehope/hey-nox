#!/bin/sh
# nox-skill: youtube_play
# description: Play a song, artist, genre, playlist or video on YouTube, including requests like 'play some country music' or 'play some country and western'. Opens the best match in Chrome on the Mac mini and checks that it is really playing.
# args: query:str Song, artist or video to play, or a YouTube URL
# side-effects: yes
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/youtube_play.py" play
