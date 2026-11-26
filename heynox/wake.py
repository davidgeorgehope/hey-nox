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

from . import fallback, voice
from .wakeword import is_wake

RATE = 24000
CHUNK = RATE // 10 * 2  # 100 ms
PREROLL_S = float(os.environ.get("HEYNOX_PREROLL_S", "10"))  # ring size; the handoff itself starts at the utterance start
LEAD_S = float(os.environ.get("HEYNOX_LEAD_S", "0.8"))  # speech starts a little before Vosk's first partial
FEED_S = float(os.environ.get("HEYNOX_FEED_S", "6"))
REFRACTORY_S = float(os.environ.get("HEYNOX_REFRACTORY_S", "1.0"))
MODEL_DIR = Path(os.environ.get("HEYNOX_VOSK_MODEL", Path.home() / ".cache/hey-nox/vosk-model-small-en-us-0.15"))
STATUS = Path(os.environ.get("HEYNOX_STATUS", voice.CONFIG / "wake.status"))
LAUNCHER = voice.REPO / "install/hey-nox"
SESSION_MAX_S = float(os.environ.get("HEYNOX_SESSION_KILL_S", voice.MAX_S + 60))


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
        self.chunks_in_utterance = 0  # chunks fed since the current utterance's first words
        self.utt_len = 0  # length of the utterance as of the last feed()
        self.final_text = ""  # set by feed() when an utterance completed without the wake phrase

    def feed(self, chunk: bytes) -> str | None:
        """Returns the matching text when the wake phrase is heard."""
        self.final_text = ""
        if self.rec.AcceptWaveform(chunk):
            text = json.loads(self.rec.Result()).get("text", "")
            self.last = ""
            self.utt_len = self.chunks_in_utterance + 1
            self.chunks_in_utterance = 0
            if text and not is_wake(text):
                self.final_text = text
        else:
            text = json.loads(self.rec.PartialResult()).get("partial", "")
            self.chunks_in_utterance = self.chunks_in_utterance + 1 if text else 0
            self.utt_len = self.chunks_in_utterance
            if text == self.last:
                return None
            self.last = text
        return text if is_wake(text) else None


def run_session(preroll: list[bytes], *, extra_args: list[str]) -> subprocess.Popen:
    proc = subprocess.Popen([str(LAUNCHER), "--once", "--preroll-stdin", *extra_args],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=False)
    try:
        proc.stdin.write(b"".join(preroll))
        proc.stdin.flush()
    except (BrokenPipeError, ValueError, OSError):
        pass  # session died instantly; the poll below notices
    return proc


def run_announce(files: list[Path], *, extra_args: list[str]) -> subprocess.Popen:
    """A short spoken session that delivers finished background jobs (no wake phrase needed)."""
    return subprocess.Popen([str(LAUNCHER), "--once", "--announce", *map(str, files), *extra_args],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def close_stdin(proc: subprocess.Popen) -> None:
    """Close and drop the session's stdin pipe, swallowing a dead reader.

    Leaving it to the garbage collector flushes the buffered writer at an arbitrary
    point; with the session already gone that raised BrokenPipeError out of
    finalisation (the traceback logged at 10:54).
    """
    if proc.stdin is None:
        return
    try:
        proc.stdin.close()
    except (BrokenPipeError, ValueError, OSError):
        pass
    proc.stdin = None


def pending_announcements() -> list[Path]:
    try:
        return sorted(p for p in voice.OUTBOX.glob("*.json") if p.is_file())
    except OSError:
        return []


def announce_fallback(files: list[Path]) -> None:
    """The voice session couldn't be reopened: say the results through TTS, then `say`."""
    for f in files:
        try:
            job = json.loads(f.read_text())
            text = job["text"]
        except (OSError, ValueError, KeyError):
            continue
        if os.environ.get("HEYNOX_SILENT") == "1":
            voice.log(f"announce fallback (silent): {text[:120]!r}")
            continue
        try:
            fallback.speak(text, key=voice.load_key(), voice=voice.VOICE)
        except Exception as exc:
            voice.log(f"announce fallback: tts failed ({exc!r}); using say")
            subprocess.run(["say", text], check=False)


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
    announcing: list[Path] = []  # outbox files the running session is delivering
    session_started = 0.0
    quiet_until = 0.0
    peak, last_beat, last_status, last_outbox = 0.0, time.time(), 0.0, 0.0
    sessions = 0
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
        # Nothing a session does (or fails to do) may end this loop: every step below is
        # guarded, so the listener outlives any number of back-to-back sessions.
        try:
            level = rms(chunk)
            peak = max(peak, level)
            now = time.time()
            if now - last_status > 5:
                STATUS.parent.mkdir(parents=True, exist_ok=True)
                STATUS.write_text(json.dumps({"ts": now, "peak_rms": round(peak, 1), "in_session": session is not None,
                                              "sessions": sessions}))
                last_status = now
            if now - last_beat > 600:
                voice.log(f"wake: alive, mic peak rms {peak:.0f} in last 10 min, {sessions} sessions")
                peak, last_beat = 0.0, now
            if session is not None:
                if session.poll() is not None:
                    voice.log(f"wake: session finished (status {session.returncode}, {now - session_started:.1f}s)")
                    close_stdin(session)
                    if announcing:
                        if session.returncode != 0:
                            announce_fallback(announcing)
                        for f in announcing:
                            f.unlink(missing_ok=True)
                        announcing = []
                    session, quiet_until = None, now + REFRACTORY_S
                    det.reset(); ring.clear()
                elif now - session_started > SESSION_MAX_S:
                    voice.log("wake: session overran; killing it")
                    session.kill()
                elif session.stdin and not announcing and now - session_started < FEED_S:
                    try:
                        session.stdin.write(chunk); session.stdin.flush()
                    except (BrokenPipeError, ValueError, OSError):
                        close_stdin(session)
                elif session.stdin:
                    close_stdin(session)
                continue
            ring.append(chunk)
            if now < quiet_until:
                continue
            if now - last_outbox > 0.5:  # background jobs that finished: say so, between conversations
                last_outbox = now
                files = pending_announcements()
                if files:
                    voice.log(f"wake: announcing {len(files)} finished job(s)")
                    announcing = files
                    session = run_announce(files, extra_args=a.session_args)
                    session_started = time.time(); sessions += 1
                    det.reset()
                    continue
            hit = det.feed(chunk)
            if len(det.final_text.split()) >= 2:
                voice.log(f"wake: heard {det.final_text[:100]!r} (no wake phrase)")
            if hit:
                voice.log(f"wake: heard {hit!r} (mic rms {level:.0f}); starting conversation")
                # Hand over the whole utterance (a run-on "hey Nox, <request>" is only recognised
                # once Vosk has heard some of it), not a fixed window ending at the hit.
                take = min(len(ring), det.utt_len + int(LEAD_S * 10) + 1)
                session = run_session(list(ring)[-take:], extra_args=a.session_args)
                session_started = time.time(); sessions += 1
                det.reset()
        except Exception as exc:  # noqa: BLE001 - keep listening no matter what
            voice.log(f"wake: loop error {exc!r}; carrying on")
            if session is not None and session.poll() is not None:
                close_stdin(session)
                session, announcing = None, []
            time.sleep(0.05)


if __name__ == "__main__":
    sys.exit(main())
