"""Always-on wake word, in two stages.

Reads mono PCM16 24 kHz from stdin (supplied by nox-ear, which owns the mic
permission).

1. Candidate: two local Vosk recognisers on the mic feed. One is restricted to the
   wake phrase (wakeword.SPOT_GRAMMAR), the other is free-form and keeps the
   near-miss rules ("hey dogs play ...") as a fallback.
2. Capture: from just before the utterance started (pre-roll, so words said in the
   same breath as "hey Nox" are kept), streamed live to xAI speech to text, whose
   VAD and end-of-turn model say when the speaker stopped. A conversation connects
   in parallel so it can answer the moment the transcript lands.
3. Verify: if the transcript says "hey Nox", it becomes the conversation's first
   turn. If not, the whole clip gets a one-shot transcription as a second opinion;
   still no "hey Nox" means a false candidate, and the waiting conversation closes
   without a sound. With no speech to text at all, the conversation gets the audio
   instead, as before.
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
import os
import subprocess
import sys
import threading
import time
import wave
from dataclasses import dataclass
from typing import Callable, Literal
from array import array
from pathlib import Path

from vosk import KaldiRecognizer, Model, SetLogLevel

from . import fallback, model as vmodel, stt, voice
from .wakeword import SPOT_GRAMMAR, addressed, heard_request, is_wake, spotted

RATE = 24000
CHUNK = RATE // 10 * 2  # 100 ms
CHUNK_S = 0.1
PREROLL_S = float(os.environ.get("HEYNOX_PREROLL_S", "10"))  # ring size; the handoff itself starts at the utterance start
LEAD_S = float(os.environ.get("HEYNOX_LEAD_S", "0.8"))  # speech starts a little before Vosk's first partial
FEED_S = float(os.environ.get("HEYNOX_FEED_S", "6"))
REFRACTORY_S = float(os.environ.get("HEYNOX_REFRACTORY_S", "1.0"))
FAIL_BACKOFF_S = float(os.environ.get("HEYNOX_WAKE_FAIL_BACKOFF_S", "60"))  # on a startup failure, before exiting
STATUS = Path(os.environ.get("HEYNOX_STATUS", voice.CONFIG / "wake.status"))
LAUNCHER = voice.REPO / "install/hey-nox"
SESSION_MAX_S = float(os.environ.get("HEYNOX_SESSION_KILL_S", voice.MAX_S + 60))
MIN_PREROLL_S = float(os.environ.get("HEYNOX_MIN_PREROLL_S", "1.5"))  # never hand over less than this before the hit
VOSK_GRACE_S = float(os.environ.get("HEYNOX_VOSK_GRACE_S", "0.5"))  # Vosk heard the end; the stream is mid-turn
MAX_CAPTURE_S = float(os.environ.get("HEYNOX_MAX_CAPTURE_S", "10"))
STT_TIMEOUT_S = float(os.environ.get("HEYNOX_STT_TIMEOUT_S", "4"))
CLIP_DIR = os.environ.get("HEYNOX_CLIP_DIR")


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
        self.heard = ""  # the latest non-empty text, partial or final
        self.ended = False

    def feed(self, chunk: bytes) -> str | None:
        """Returns the matching text when the wake phrase is heard."""
        self.final_text = ""
        self.ended = self.rec.AcceptWaveform(chunk)  # Vosk's own end of utterance
        res = json.loads(self.rec.Result() if self.ended else self.rec.PartialResult())
        if self.ended:
            text = res.get("text", "")
            self.heard = text or self.heard
            self.last = ""
            self.utt_len = self.chunks_in_utterance + 1
            self.chunks_in_utterance = 0
            if text and not is_wake(text):
                self.final_text = text
        else:
            text = res.get("partial", "")
            self.chunks_in_utterance = self.chunks_in_utterance + 1 if text else 0
            self.utt_len = self.chunks_in_utterance
            if text == self.last:
                return None
            self.last = text
            self.heard = text or self.heard
        return text if is_wake(text) else None


class Spotter:
    """Vosk restricted to the wake phrase: says "hey knox" or [unk], nothing else."""

    def __init__(self, model: Model):
        self.model = model
        self.reset()

    def reset(self) -> None:
        self.rec = KaldiRecognizer(self.model, RATE, SPOT_GRAMMAR)
        self.chunks_in_utterance = 0
        self.utt_len = 0

    def feed(self, chunk: bytes) -> str | None:
        if self.rec.AcceptWaveform(chunk):
            text = json.loads(self.rec.Result()).get("text", "")
            self.utt_len, self.chunks_in_utterance = self.chunks_in_utterance + 1, 0
        else:
            text = json.loads(self.rec.PartialResult()).get("partial", "")
            self.chunks_in_utterance = self.chunks_in_utterance + 1 if text else 0
            self.utt_len = self.chunks_in_utterance
        return text if spotted(text) else None


@dataclass(frozen=True)
class Outcome:
    kind: Literal["answer", "ignore", "handoff"]  # handoff: no transcript at all, give the session the audio
    text: str = ""
    via: str = ""  # which transcript decided: "stream" or "clip"
    end_s: float | None = None  # where speech ended, in seconds from the start of the clip


class Clip:
    """One wake candidate: pre-roll plus live audio, streamed to speech to text.

    It ends as soon as the stream's server says the speaker finished a turn and the
    transcript so far contains "hey Nox". Otherwise the whole clip gets a one-shot
    pass, as a second opinion (the stream sometimes mishears the name in the first
    second), once Vosk has heard the end of the utterance and the stream has too
    (or VOSK_GRACE_S later), when the stream stops, or when the clip hits max_s.
    """

    def __init__(self, preroll: list[bytes], *, t_first: float, stream, transcribe: Callable[[bytes], stt.Transcript],
                 pool: concurrent.futures.Executor, max_s: float = MAX_CAPTURE_S):
        self.chunks = list(preroll)
        self.t_first = t_first  # wall time at the start of the first chunk
        self.live_from = t_first + len(preroll) * CHUNK_S
        self.stream, self.transcribe, self.pool, self.max_s = stream, transcribe, pool, max_s
        self.verify: concurrent.futures.Future | None = None
        self.vosk_end: float | None = None

    def add(self, chunk: bytes) -> None:
        self.chunks.append(chunk)
        if self.verify is None:
            self.stream.feed(chunk)

    def poll(self, now: float, vosk_ended: bool) -> Outcome | None:
        if self.verify is None:
            s = self.stream
            if s.turn_ended and heard_request(s.text) is not None:
                return Outcome("answer", s.text, "stream", s.end_s)
            if vosk_ended and self.vosk_end is None:
                self.vosk_end = now
            vosk_done = self.vosk_end is not None and (s.done.is_set() or s.turn_ended or now - self.vosk_end >= VOSK_GRACE_S)
            if vosk_done or (s.done.is_set() and s.error is None) or now - self.live_from >= self.max_s:
                s.close()
                self.verify = self.pool.submit(self.transcribe, b"".join(self.chunks))
            return None
        if not self.verify.done():
            return None
        try:
            t = self.verify.result()
        except Exception:  # noqa: BLE001 - network or API: fall back to what the stream had
            if self.stream.error is not None:
                return Outcome("handoff")
            return Outcome("ignore", self.stream.text, "stream", self.stream.end_s)
        return Outcome("answer" if heard_request(t.text) is not None else "ignore", t.text, "clip", t.end_s)


WAKE_LEAD_S = 0.2  # keep a little audio before "hey" so the word is not clipped


def from_wake(model: Model, chunks: list[bytes]) -> list[bytes]:
    """The handoff audio (no speech to text available) cut to start at the spotted "hey Nox".

    The grammar spotter's word times locate the phrase; if it is not found the audio is kept whole.
    """
    pcm = b"".join(chunks)
    try:
        rec = KaldiRecognizer(model, RATE, SPOT_GRAMMAR)
        rec.SetWords(True)
        words: list[dict] = []
        for i in range(0, len(pcm), CHUNK):
            if rec.AcceptWaveform(pcm[i:i + CHUNK]):
                words += json.loads(rec.Result()).get("result", [])
        words += json.loads(rec.FinalResult()).get("result", [])
    except Exception as exc:  # noqa: BLE001
        voice.log(f"wake: could not locate the wake phrase in the handoff audio ({exc!r})")
        return chunks
    for w1, w2 in zip(words, words[1:]):
        if w1["word"] == "hey" and w2["word"] in ("knox", "knocks"):
            start = max(0.0, float(w1["start"]) - WAKE_LEAD_S)
            cut = int(start / CHUNK_S)
            if cut:
                voice.log(f"wake: handoff audio trimmed to {start:.1f}s, at the wake phrase")
            return chunks[cut:]
    return chunks


def save_wav(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)


def transcribe(pcm: bytes) -> stt.Transcript:
    return stt.transcribe(pcm, key=voice.load_key(), rate=RATE, keyterms=voice.KEYTERMS, timeout=STT_TIMEOUT_S)


def open_stream(preroll: list[bytes]) -> stt.Stream:
    return stt.Stream(b"".join(preroll), key=voice.load_key(), rate=RATE, keyterms=voice.KEYTERMS)


def prewarm(*, extra_args: list[str]) -> subprocess.Popen:
    """A conversation that connects now and waits for the transcript on stdin."""
    return subprocess.Popen([str(LAUNCHER), "--once", "--heard-stdin", *extra_args], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def answer(proc: subprocess.Popen, text: str, speech_end: float, *, extra_args: list[str],
           vosk: str | None = None) -> subprocess.Popen:
    """Hand the transcript to the waiting conversation (or a fresh one if it died)."""
    line = (json.dumps({"text": text, "speech_end": round(speech_end, 3), "vosk": vosk}) + "\n").encode()
    for attempt in (proc, None):
        p = attempt or prewarm(extra_args=extra_args)
        try:
            p.stdin.write(line); p.stdin.flush()
            close_stdin(p)
            return p
        except (BrokenPipeError, ValueError, OSError):
            close_stdin(p)
    return p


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


def drain(src, stop: threading.Event) -> threading.Thread:
    """Read and discard the mic feed until stop is set, so nox-ear's pipe writes never block."""
    def run():
        while not stop.is_set():
            if not src.read(CHUNK):
                return
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def load_model(src, from_stdin: bool) -> Model | None:
    """Find (or fetch) and load the Vosk model. On failure: log it, record a rate-limited
    voice_error, and keep draining the mic feed for FAIL_BACKOFF_S so nox-ear restarts us
    about once a minute instead of every 3 s. Returns None on failure."""
    stop = threading.Event()
    if from_stdin:
        drain(src, stop)
    try:
        d = vmodel.ensure(log=voice.log)
        m = Model(str(d))
        vmodel.clear_outage()
        return m
    except Exception as exc:
        reason = "vosk model unavailable" if isinstance(exc, vmodel.ModelError) else "vosk model failed to load"
        voice.log(f"wake: CANNOT START: {reason}: {exc}; exiting in {FAIL_BACKOFF_S:.0f} s")
        try:
            vmodel.record_outage(reason, str(exc))
        except Exception as e2:
            voice.log(f"wake: could not record outage: {e2!r}")
        time.sleep(FAIL_BACKOFF_S)
        return None
    finally:
        stop.set()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", help="read a raw PCM16 24 kHz file instead of stdin (tests)")
    ap.add_argument("--session-args", nargs=argparse.REMAINDER, default=[], help="extra args for the session")
    a = ap.parse_args()
    SetLogLevel(-1)
    src = open(a.input, "rb") if a.input else sys.stdin.buffer
    model = load_model(src, from_stdin=not a.input)
    if model is None:
        return 1
    det = Detector(model)
    spot = Spotter(model)
    pool = concurrent.futures.ThreadPoolExecutor(1)
    clip: Clip | None = None
    waiting: subprocess.Popen | None = None  # the conversation connecting while the clip is transcribed
    ring: collections.deque[bytes] = collections.deque(maxlen=int(PREROLL_S * 10))
    session: subprocess.Popen | None = None
    announcing: list[Path] = []  # outbox files the running session is delivering
    session_started = 0.0
    quiet_until = 0.0
    peak, last_beat, last_status, last_outbox = 0.0, time.time(), 0.0, 0.0
    sessions = 0
    voice.log(f"wake: listening (model {vmodel.NAME})")
    replay_at = time.time()
    while True:
        chunk = src.read(CHUNK)
        if a.input:  # replay at real time, on a fixed clock so processing time doesn't stretch it
            replay_at += CHUNK_S
            time.sleep(max(0.0, replay_at - time.time()))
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
                    det.reset(); spot.reset(); ring.clear()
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
            if clip is not None:
                det.feed(chunk)  # for the log: what Vosk made of the whole request
                clip.add(chunk)
                out = clip.poll(now, det.ended)
                if out is None:
                    continue
                clip.stream.close()
                end = now if out.end_s is None else clip.t_first + out.end_s
                voice.log(f"wake: {out.kind} {out.text!r} (from {out.via or '-'}, vosk {det.heard!r}, "
                          f"{len(clip.chunks) * CHUNK_S:.1f}s clip, decided {now - end:.2f}s after end of speech)")
                if CLIP_DIR:  # debugging only: keep the clips
                    save_wav(Path(CLIP_DIR) / f"{time.strftime('%Y%m%d-%H%M%S')}-{out.kind}.wav", b"".join(clip.chunks))
                if out.kind == "answer":
                    said = addressed(out.text)  # from "hey Nox" on; earlier chatter is dropped
                    if said != out.text:
                        voice.log(f"wake: forwarding {said!r}")
                    session = answer(waiting, said, end, extra_args=a.session_args, vosk=det.heard)
                else:
                    close_stdin(waiting)  # EOF: the waiting conversation closes without a sound
                    if out.kind == "handoff":
                        session = run_session(from_wake(model, clip.chunks), extra_args=a.session_args)
                if session is not None:
                    session_started = time.time(); sessions += 1
                clip = waiting = None
                det.reset(); spot.reset()
                continue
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
                    det.reset(); spot.reset()
                    continue
            hit = det.feed(chunk)
            spot_hit = spot.feed(chunk)
            if len(det.final_text.split()) >= 2 and not spot_hit:
                voice.log(f"wake: heard {det.final_text[:100]!r} (no wake phrase)")
            if hit or spot_hit:
                voice.log(f"wake: candidate (vosk {det.heard!r}, spotter {spot_hit!r}, mic rms {level:.0f}); capturing")
                # Start from the whole utterance so far (a run-on "hey Nox, <request>" is only
                # recognised once Vosk has heard some of it), plus a lead-in.
                utt = max(det.utt_len, spot.utt_len)
                take = min(len(ring), max(utt + int(LEAD_S * 10) + 1, int(MIN_PREROLL_S * 10)))
                preroll = list(ring)[-take:]
                clip = Clip(preroll, t_first=now + CHUNK_S - len(preroll) * CHUNK_S, stream=open_stream(preroll),
                            transcribe=transcribe, pool=pool)
                waiting = prewarm(extra_args=a.session_args)
        except Exception as exc:  # noqa: BLE001 - keep listening no matter what
            voice.log(f"wake: loop error {exc!r}; carrying on")
            if session is not None and session.poll() is not None:
                close_stdin(session)
                session, announcing = None, []
            time.sleep(0.05)


if __name__ == "__main__":
    sys.exit(main())
