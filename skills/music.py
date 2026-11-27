"""Play music in the Music app (Apple Music) and prove it is playing. Used by music_*.sh.

How a request becomes audio (first that works wins):
1. Drum and bass in any spelling ("dnb", "drum n bass", and the "drummer beats" mishearing)
   plays the UKF Liquid Drum and Bass playlist on shuffle.
2. A playlist in the library with that exact name plays straight from AppleScript.
3. Apple Music's public search page picks the best match: a playlist or album (shuffled),
   a song (that song, then Autoplay carries on), or an artist (their top songs). The page is
   opened in Music and its Play / Shuffle button is pressed through Accessibility.
4. Library tracks matching the name, artist, album or genre.
5. YouTube in Chrome (youtube_play.py), only if Music could not start anything.

Music is driven by build/NoxMusic.app (music/NoxMusic.swift), which holds the Automation and
Accessibility grants. NOX_VERIFY=1 runs the post-check instead: is Music still playing and
advancing 60 s later?

Env: HEYNOX_MUSIC_HELPER (music/nox-music.sh), HEYNOX_MUSIC_NO_YOUTUBE=1 (tests).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HELPER = os.environ.get("HEYNOX_MUSIC_HELPER", str(REPO / "music/nox-music.sh"))
LIQUID_DNB = ("UKF Liquid Drum and Bass",
              "https://music.apple.com/us/playlist/liquid-drum-and-bass/pl.2b57961926fc45f7b586230a96fa7cae")
DNB = re.compile(r"\b(?:drum\s*(?:and|&|n|'n'?)?\s*bass|drum\s*(?:and|n)\s*base|drummer\s*(?:and\s*)?(?:bass|beats?)|"
                 r"drum\s*beats?|dnb|d\s*(?:and|&|n)\s*b|liquid(?:\s+d\w*)?|jungle)\b")
FILLER = re.compile(r"^(?:some|a\s+bit\s+of|a\s+little|the|me)\s+|\s+(?:on|from|in)\s+(?:youtube|apple\s+music|spotify|music)$"
                    r"|\s+(?:please|for\s+me|now)$")
PLAYABLE = ("playlist", "album", "song", "artist")
# Library fallback for drum and bass when Apple Music pages can't be driven.
DNB_ARTISTS = ("Hybrid Minds", "Grace Barton", "Sub Focus", "Netsky", "High Contrast", "Wilkinson", "Dimension",
               "Fred V", "Metrik", "Calibre", "Lenzman", "Technimatic", "BCee", "Pendulum", "Chase & Status",
               "Rudimental", "Camo & Krooked", "Andy C", "Mohican Sun", "Dawn Wall")


class MusicError(RuntimeError):
    pass


def helper(*args: str, timeout: float = 45) -> tuple[bool, str]:
    out = subprocess.run([HELPER, *args], capture_output=True, text=True, timeout=timeout)
    text = (out.stdout or "").strip()
    return (not text.startswith("error") and out.returncode == 0), text


def osa(script: str, timeout: float = 30) -> str:
    with tempfile.NamedTemporaryFile("w", suffix=".applescript", delete=False) as f:
        f.write(script)
    try:
        ok, text = helper("osa", f.name, timeout=timeout)
    finally:
        os.unlink(f.name)
    if not ok:
        raise MusicError(text.removeprefix("error").strip())
    return text


def asq(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def clean(query: str) -> str:
    q = re.sub(r"\s+", " ", query.lower().replace("&", " and ")).strip(" .,!?")
    for _ in range(3):
        q = FILLER.sub("", q).strip()
    return q


def now_playing() -> dict:
    text = osa('tell application "Music"\n if player state is stopped then return "stopped"\n'
               ' set t to current track\n return (player state as text) & tab & (name of t) & tab & (artist of t)'
               ' & tab & (player position as text) & tab & (persistent ID of t)\nend tell')
    parts = text.split("\t")
    if parts[0] != "playing" and len(parts) < 5:
        return {"state": parts[0]}
    return {"state": parts[0], "track": parts[1], "artist": parts[2],
            "position": float(parts[3] or 0), "id": parts[4]}


def search_catalog(query: str) -> list[dict]:
    """Top results from Apple Music's public search page, best first."""
    req = urllib.request.Request("https://music.apple.com/us/search?term=" + urllib.parse.quote(query),
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en-US"})
    for attempt in (1, 2):  # one retry: the odd TLS reset
        try:
            html = urllib.request.urlopen(req, timeout=12).read().decode("utf-8", "replace")
            break
        except OSError:
            if attempt == 2:
                raise
    m = re.search(r'<script[^>]*id="serialized-server-data"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        raise MusicError("no search data")
    data = json.loads(m.group(1))
    data = data["data"] if isinstance(data, dict) else data
    sections = data[0]["data"]["sections"]
    results = []
    for sec in sections:
        if not str(sec.get("id", "")).startswith("top-search"):
            continue
        for it in sec.get("items") or []:
            cd = it.get("contentDescriptor") or {}
            # "Song · Queen", "Playlist · Apple Music Jazz", "Artist"
            by = str(it.get("subtitle") or "").split("·", 1)
            results.append({"kind": cd.get("kind"), "url": cd.get("url"), "title": it.get("title") or "",
                            "by": by[1].strip() if len(by) > 1 else ""})
    return results


def pick(query: str, results: list[dict]) -> dict | None:
    """The result to play: an exact artist / song / album / playlist name first ("sub focus",
    "bohemian rhapsody"), then a song named with its artist ("queen bohemian rhapsody"), then
    the first playlist for genre-style requests ("country and western"), else the top hit."""
    usable = [r for r in results[:10] if r["kind"] in PLAYABLE and r.get("url")]
    if not usable:
        return None
    for kind in ("artist", "song", "album", "playlist"):
        exact = [r for r in usable if r["kind"] == kind and clean(r["title"]) == query]
        if exact:
            return exact[0]
    for r in usable:
        if r["kind"] == "song" and clean(r["title"]) in query and clean(r["by"]) and clean(r["by"]) in query:
            return r
    lists = [r for r in usable if r["kind"] == "playlist"]
    return lists[0] if lists else usable[0]


def music_url(url: str) -> str:
    return re.sub(r"^https?://", "music://", url)


def open_and_play(url: str, button: str) -> dict:
    ok, text = helper("open", music_url(url), button, "25", timeout=60)
    if not ok:
        raise MusicError(text.removeprefix("error").strip() or "Music did not start")
    line = text.splitlines()[-1].split("\t")
    return {"state": line[0], "track": line[1] if len(line) > 1 else "", "artist": line[2] if len(line) > 2 else ""}


def wait_playing(before: dict, timeout: float = 10) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        np = now_playing()
        if np["state"] == "playing" and np.get("id") != before.get("id"):
            return np
        time.sleep(0.5)
    raise MusicError(f"Music never started ({now_playing().get('state')})")


def play_library_playlist(query: str) -> dict | None:
    names = osa('tell application "Music" to get name of every user playlist').split("\t")
    hit = next((n for n in names if n and n.lower() == query), None)
    if not hit:
        return None
    before = now_playing()
    osa(f'tell application "Music" to play playlist {asq(hit)}')
    return {**wait_playing(before), "source": f"your playlist {hit}"}


def play_library_tracks(query: str) -> dict | None:
    if DNB.search(query):
        names = "{" + ", ".join(asq(a) for a in DNB_ARTISTS) + "}"
        found = osa(f'tell application "Music"\n repeat with a in {names}\n'
                    '  set r to (every track of library playlist 1 whose artist contains (a as text))\n'
                    '  if r is not {} then\n   set shuffle enabled to true\n'
                    '   play some item of r\n   return "ok"\n  end if\n end repeat\n return "none"\nend tell')
        if found == "ok":
            return {**wait_playing({}), "source": "your library"}
    q = asq(query)
    found = osa(f'tell application "Music"\n set r to search library playlist 1 for {q}\n'
                f' if r is {{}} then set r to (every track of library playlist 1 whose genre contains {q})\n'
                ' if r is {} then return "none"\n set shuffle enabled to true\n play item 1 of r\n'
                ' return (count of r) as text\nend tell')
    if found == "none":
        return None
    return {**wait_playing({}), "source": "your library"}


def play(query: str) -> str:
    q = clean(query)
    if not q:
        return "What should I play?"
    errors = []
    if DNB.search(q):
        try:
            np = open_and_play(LIQUID_DNB[1], "shuffle")
            print(f"music: {q!r} -> {LIQUID_DNB[0]}: {np}", file=sys.stderr)
            return f"Playing {LIQUID_DNB[0]} in Apple Music, starting with {np['track']} by {np['artist']}."
        except (MusicError, subprocess.TimeoutExpired) as exc:
            errors.append(f"liquid dnb: {exc}")
    try:
        np = play_library_playlist(q)
        if np:
            return f"Playing {np['source']}, starting with {np['track']} by {np['artist']}."
    except (MusicError, subprocess.TimeoutExpired) as exc:
        errors.append(f"library playlist: {exc}")
    try:
        choice = pick(q, search_catalog(q))
        if choice:
            np = open_and_play(choice["url"], "shuffle" if choice["kind"] in ("playlist", "album") else "play")
            print(f"music: {q!r} -> {choice}: {np}", file=sys.stderr)
            what = {"playlist": f"the {choice['title']} playlist", "album": f"the album {choice['title']}",
                    "artist": choice["title"], "song": f"{choice['title']} by {choice['by']}"}
            return f"Playing {what[choice['kind']]} in Apple Music" + (
                "." if choice["kind"] == "song" else f", starting with {np['track']} by {np['artist']}.")
    except (MusicError, subprocess.TimeoutExpired, OSError, ValueError, KeyError) as exc:
        errors.append(f"apple music: {exc}")
    try:
        np = play_library_tracks(q)
        if np:
            return f"Playing {np['track']} by {np['artist']} from your library."
    except (MusicError, subprocess.TimeoutExpired) as exc:
        errors.append(f"library: {exc}")
    print("music: " + "; ".join(errors), file=sys.stderr)
    if os.environ.get("HEYNOX_MUSIC_NO_YOUTUBE") == "1":
        raise MusicError("; ".join(errors) or "nothing matched")
    sys.path.insert(0, str(Path(__file__).parent))
    import asyncio
    import youtube_play  # noqa: E402 - the fallback only
    return asyncio.run(youtube_play.play(query)) + " Apple Music didn't work, so it's on YouTube."


def control(action: str) -> str:
    if action == "pause":
        osa('tell application "Music" to pause')
        try:  # the YouTube fallback may be the one playing
            sys.path.insert(0, str(Path(__file__).parent))
            import asyncio
            import youtube_play
            asyncio.run(youtube_play.stop())
        except Exception:  # noqa: BLE001
            pass
        return "Paused the music."
    if action == "resume":
        osa('tell application "Music" to play')
        np = now_playing()
        return f"Playing {np['track']} by {np['artist']}." if np["state"] == "playing" else "There's nothing to resume."
    if action == "next":
        before = now_playing()
        osa('tell application "Music" to next track')
        for _ in range(16):  # streamed tracks take a few seconds to load
            time.sleep(0.5)
            np = now_playing()
            if np["state"] == "playing" and np.get("id") != before.get("id"):
                break
        else:
            return "There's no next song."
        return f"Next up, {np['track']} by {np['artist']}."
    if action == "status":
        np = now_playing()
        return f"{np['track']} by {np['artist']}." if np["state"] == "playing" else "Nothing is playing."
    raise MusicError(f"unknown action {action}")


def verify(action: str) -> tuple[bool, str]:
    """Post-check for music_play: still playing and advancing, or paused on request."""
    np = now_playing()
    if action != "play":
        return True, f"music {np['state']}"
    if np["state"] != "playing":
        return False, f"Music is {np['state']}"
    time.sleep(2)
    again = now_playing()
    if again["state"] != "playing" or (again.get("id") == np.get("id") and again["position"] <= np["position"]):
        return False, f"Music is not advancing ({again['state']} at {again.get('position')}s)"
    return True, f"playing {again['track']} by {again['artist']} at {again['position']:.0f}s"


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "play"
    try:
        if os.environ.get("NOX_VERIFY") == "1":
            ok, why = verify(action)
            print(("ok: " if ok else "fail: ") + why)
            return 0 if ok else 1
        if action == "play":
            print(play(os.environ.get("NOX_ARG_QUERY", "").strip()))
        else:
            print(control(action))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(f"music {action} failed: {exc}", file=sys.stderr)
        print("I couldn't get the music going." if action == "play" else "I couldn't reach the Music app.")
        return 1


if __name__ == "__main__":
    sys.exit(main())
