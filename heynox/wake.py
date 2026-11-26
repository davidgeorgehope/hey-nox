"""Always-on wake word: local streaming speech-to-text (Vosk) on the mic feed.

Reads mono PCM16 24 kHz from stdin (supplied by nox-ear, which owns the mic
permission). On "hey Nox" it starts a conversation and hands over the audio from
just before the wake phrase plus the live mic until the session has its own, so a
run-on "hey Nox what's the weather" needs no pause.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import subprocess
import sys
import threading
import time
from array import array
from pathlib import Path

from vosk import KaldiRecognizer, Model, SetLogLevel

from . import voice
from .wakeword import is_wake

RATE = 24000
CHUNK = RATE // 10 * 2  # 100 ms
PREROLL_S = float(os.environ.get("HEYNOX_PREROLL_S", "1.8"))
FEED_S = float(os.environ.get("HEYNOX_FEED_S", "6"))
REFRACTORY_S = float(os.environ.get("HEYNOX_REFRACTORY_S", "1.0"))
MODEL_DIR = Path(os.environ.get("HEYNOX_VOSK_MODEL", Path.home() / ".cache/hey-nox/vosk-model-small-en-us-0.15"))
STATUS = voice.CONFIG / "wake.status"
LAUNCHER = voice.REPO / "install/hey-nox"


def rms(pcm: bytes) -> float:
    x = array("h")
    x.frombytes(pcm[: len(pcm) // 2 * 2])
    return math.sqrt(sum(v * v for v in x) / len(x)) if x else 0.0


class Detector:
    def __init__(self, model: Model):
        self.model = model
        self.reset()

    def reset(self) -> None:
        self.rec = KaldiRecognizer(self.model, RATE)
        self.last = ""

    def feed(self, chunk: bytes) -> str | None:
        """Returns the matching text when the wake phrase is heard."""
        if self.rec.AcceptWaveform(chunk):
            text = json.loads(self.rec.Result()).get("text", "")
            self.last = ""
        else:
            text = json.loads(self.rec.PartialResult()).get("partial", "")
            if text == self.last:
                return None
            self.last = text
        return text if is_wake(text) else None


def run_session(ring: collections.deque, stdin, *, extra_args: list[str]) -> subprocess.Popen:
    proc = subprocess.Popen([str(LAUNCHER), "--once", "--preroll-stdin", *extra_args],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=False)
    proc.stdin.write(b"".join(ring))
    proc.stdin.flush()
    return proc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="read a raw PCM16 24 kHz file instead of stdin (tests)")
    ap.add_argument("--session-args", nargs=argparse.REMAINDER, default=[], help="extra args for the session")
    a = ap.parse_args()
    SetLogLevel(-1)
    model = Model(str(MODEL_DIR))
    det = Detector(model)
    src = open(a.input, "rb") if a.input else sys.stdin.buffer
    ring: collections.deque[bytes] = collections.deque(maxlen=int(PREROLL_S * 10))
    session: subprocess.Popen | None = None
    session_started = 0.0
    quiet_until = 0.0
    peak, last_beat, last_status = 0.0, time.time(), 0.0
    voice.log(f"wake: listening (model {MODEL_DIR.name})")
    while True:
        chunk = src.read(CHUNK)
        if a.input:
            time.sleep(0.1)  # replay at real time
        if len(chunk) < CHUNK:
            if a.input and session:
                session.wait()
            voice.log("wake: audio input ended")
            return 0
        level = rms(chunk)
        peak = max(peak, level)
        now = time.time()
        if now - last_status > 5:
            STATUS.parent.mkdir(parents=True, exist_ok=True)
            STATUS.write_text(json.dumps({"ts": now, "peak_rms": round(peak, 1), "in_session": session is not None}))
            last_status = now
        if now - last_beat > 600:
            voice.log(f"wake: alive, mic peak rms {peak:.0f} in last 10 min")
            peak, last_beat = 0.0, now
        if session is not None:
            if session.poll() is not None:
                voice.log(f"wake: session finished (status {session.returncode})")
                session, quiet_until = None, now + REFRACTORY_S
                det.reset(); ring.clear()
            elif session.stdin and now - session_started < FEED_S:
                try:
                    session.stdin.write(chunk); session.stdin.flush()
                except (BrokenPipeError, ValueError):
                    pass
            elif session.stdin:
                try:
                    session.stdin.close()
                except (BrokenPipeError, ValueError):
                    pass
            continue
        ring.append(chunk)
        if now < quiet_until:
            continue
        hit = det.feed(chunk)
        if hit:
            voice.log(f"wake: heard {hit!r} (mic rms {level:.0f}); starting conversation")
            session = run_session(ring, src, extra_args=a.session_args)
            session_started = time.time()
            det.reset()


if __name__ == "__main__":
    sys.exit(main())
