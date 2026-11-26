"""Play a song or video on YouTube in Chrome and prove it's playing. Used by youtube_play.sh / youtube_stop.sh.

Chrome is driven over the DevTools protocol (localhost only) in its own profile
(~/.config/hey-nox/chrome), so no macOS automation permission is needed and the
autoplay policy is relaxed for that profile. One tab is reused, so a new song
replaces the last one instead of piling up.

Env: HEYNOX_YT_PORT (9333), HEYNOX_YT_PROFILE, HEYNOX_YT_MUTE=1 (launch Chrome with
--mute-audio: silent tests), HEYNOX_YTDLP (path to yt-dlp).
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

PORT = int(os.environ.get("HEYNOX_YT_PORT", "9333"))
PROFILE = os.environ.get("HEYNOX_YT_PROFILE", str(Path.home() / ".config/hey-nox/chrome"))
MUTE = os.environ.get("HEYNOX_YT_MUTE") == "1"
CHROME = "/Applications/Google Chrome.app"
BASE = f"http://127.0.0.1:{PORT}"

STATE_JS = """(() => { const v = document.querySelector('video'); if (!v) return null;
  return {paused: v.paused, t: v.currentTime, ready: v.readyState, muted: v.muted, vol: v.volume,
          ad: !!document.querySelector('.ad-showing'), title: document.title, url: location.href}; })()"""


def http(path: str, method: str = "GET", timeout: float = 5):
    req = urllib.request.Request(BASE + path, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read().decode()
    return json.loads(body) if body.strip().startswith(("{", "[")) else body


def resolve(query: str) -> tuple[str, str]:
    """(video id, title) for a URL or a search phrase."""
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})", query)
    if m:
        return m.group(1), query
    try:  # the public search page is ~1 s; yt-dlp (~4 s) is the fallback
        return search_page(query)
    except Exception:  # noqa: BLE001
        pass
    ytdlp = os.environ.get("HEYNOX_YTDLP") or str(Path.home() / ".local/bin/yt-dlp")
    if not Path(ytdlp).exists():
        ytdlp = shutil.which("yt-dlp") or ""
    if ytdlp:
        out = subprocess.run([ytdlp, "--no-download", "--no-playlist", "--no-update", "--print", "%(id)s\t%(title)s",
                              f"ytsearch1:{query}"], capture_output=True, text=True, timeout=60)
        line = (out.stdout.strip().splitlines() or [""])[0]
        if out.returncode == 0 and "\t" in line:
            vid, title = line.split("\t", 1)
            return vid, title
    raise RuntimeError("no YouTube result")


def search_page(query: str) -> tuple[str, str]:
    req = urllib.request.Request("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query),
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "replace")
    m = re.search(r'"videoRenderer":\{"videoId":"([\w-]{11})".*?"title":\{"runs":\[\{"text":"(.*?)"\}', html)
    if not m:
        raise RuntimeError("no YouTube result")
    return m.group(1), json.loads(f'"{m.group(2)}"')


def ensure_chrome() -> None:
    try:
        http("/json/version")
        return
    except OSError:
        pass
    args = [f"--user-data-dir={PROFILE}", f"--remote-debugging-port={PORT}", "--remote-allow-origins=*",
            "--autoplay-policy=no-user-gesture-required", "--no-first-run", "--no-default-browser-check", "about:blank"]
    if MUTE:
        args.insert(0, "--mute-audio")
    subprocess.Popen(["open", "-na", CHROME, "--args", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(60):
        time.sleep(0.5)
        try:
            http("/json/version")
            return
        except OSError:
            continue
    raise RuntimeError("Chrome did not start")


def page_target() -> dict:
    pages = [t for t in http("/json/list") if t.get("type") == "page"]
    yt = [t for t in pages if "youtube.com" in t.get("url", "")]
    if yt or pages:
        return (yt or pages)[0]
    return http("/json/new?about:blank", method="PUT")


class Tab:
    def __init__(self, ws):
        self.ws, self.n = ws, 0

    async def call(self, method: str, **params):
        self.n += 1
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        while True:
            msg = json.loads(await self.ws.recv())
            if msg.get("id") == self.n:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})

    async def js(self, expr: str):
        r = await self.call("Runtime.evaluate", expression=expr, returnByValue=True)
        return r.get("result", {}).get("value")


async def play(query: str) -> str:
    vid, title = resolve(query)
    ensure_chrome()
    target = page_target()
    async with websockets.connect(target["webSocketDebuggerUrl"], max_size=None, open_timeout=10) as ws:
        tab = Tab(ws)
        await tab.call("Page.enable")
        await tab.call("Page.navigate", url=f"https://www.youtube.com/watch?v={vid}&autoplay=1")
        deadline, state = time.time() + 25, None
        while time.time() < deadline:
            await asyncio.sleep(0.7)
            state = await tab.js(STATE_JS)
            if not state or state["ready"] < 2 or vid not in state["url"]:
                continue
            if state["paused"]:
                await tab.js("document.querySelector('video').play()")  # autoplay was refused: start it ourselves
                continue
            t0 = state["t"]
            await asyncio.sleep(1.5)
            again = await tab.js(STATE_JS)  # really advancing, not a frozen first frame
            if again and not again["paused"] and again["t"] > t0:
                try:
                    await tab.call("Page.bringToFront")
                except RuntimeError:
                    pass
                if again["ad"]:  # try to skip the ad for a few seconds
                    for _ in range(8):
                        await tab.js("(document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button-modern, "
                                     ".ytp-ad-skip-button')||{click(){}}).click()")
                        await asyncio.sleep(1)
                        again = await tab.js(STATE_JS) or again
                        if not again["ad"]:
                            break
                note = " An ad is playing first." if again["ad"] else ""
                print(f"playing: {title} [{vid}] t={again['t']:.1f}s muted={again['muted']} vol={again['vol']}",
                      file=sys.stderr)
                return f"Playing {title} on YouTube.{note}"
    raise RuntimeError(f"playback did not start for {title} (state {state})")


async def stop() -> str:
    try:
        pages = http("/json/list")
    except OSError:
        return "Nothing is playing."
    stopped = False
    for t in pages:
        if t.get("type") == "page" and "youtube.com" in t.get("url", ""):
            async with websockets.connect(t["webSocketDebuggerUrl"], max_size=None, open_timeout=10) as ws:
                await Tab(ws).js("document.querySelector('video') && document.querySelector('video').pause()")
            stopped = True
    return "Stopped the video." if stopped else "Nothing is playing."


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) > 1 else "play"
    try:
        if action == "stop":
            print(asyncio.run(stop()))
        else:
            q = os.environ.get("NOX_ARG_QUERY", "").strip()
            if not q:
                print("What should I play?")
            else:
                print(asyncio.run(play(q)))
    except Exception as exc:  # noqa: BLE001
        print(f"youtube_play failed: {exc}", file=sys.stderr)
        print("I couldn't get that playing on YouTube.")
        sys.exit(1)
