#!/bin/sh
# nox-skill: music_play
# description: Play music in Apple Music on the Mac mini: a genre ('some country and western', 'drum and bass', 'jazz'), an artist, a song, an album or a playlist. Use this for every play-music request.
# args: query:str What to play, in the user's words (genre, artist, song, album or playlist)
# side-effects: yes
# verify-after: 60
exec "$(dirname "$0")/../.venv/bin/python" "$(dirname "$0")/music.py" play
