"""Room-aware "Hey Nox" on the Tapo cameras (all rooms, one process).

Listens to one Tapo camera's microphone through the local go2rtc restream
(rtsp://127.0.0.1:8080/<camera>, PCMA 8 kHz), decoded and upsampled by ffmpeg to
the 24 kHz PCM16 mono that heynox.wake expects, and runs the same two-stage local
wake word (Vosk grammar spotter + free-form recogniser) and the same clip
verification (xAI speech to text, "hey Nox" check, chatter before the wake word
dropped) as the USB-mic listener.

When a wake is confirmed:
  1. a short chime plays on that camera's speaker,
  2. the transcript goes to the normal Hey Nox conversation
     (install/hey-nox --once --heard-stdin), started with HEYNOX_TAPO_ROOM=<camera>
     so its replies are rendered to WAV and played on that camera's speaker, and
     its follow-up listening reads this camera's microphone (see tapo_audio.py),
  3. while the chime or a reply plays on the camera, and for TAPO_COOLDOWN_S after,
     the camera audio is replaced by silence for the wake detector and the
     conversation, so Nox never hears itself.

The camera speaker is driven through nox-cam's own camera-speakers module (same
Tapo login, padding and talk-stream handling as house announcements), and house
announcement mutes are respected.

    python -m heynox.tapo_room [--cameras kitchen,bedroom1,...]   (default: every Tapo speaker camera)
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import fcntl
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

from vosk import SetLogLevel

from . import voice
from .wake import (CHUNK, CHUNK_S, FEED_S, LEAD_S, MIN_PREROLL_S, PREROLL_S, REFRACTORY_S, SESSION_MAX_S,
                   Clip, Detector, Spotter, from_wake, load_model, rms, run_session, save_wav)
from .wakeword import addressed

TAPO_CAMERAS = ["bedroom1", "bedroom2", "bedroom3", "kitchen", "landing", "pool"]  # nox-cam SPEAKER_CAMS
CAMERA = "all"  # log prefix
RTSP_BASE = os.environ.get("TAPO_ROOM_RTSP", "rtsp://127.0.0.1:8080")
FFMPEG = os.environ.get("TAPO_ROOM_FFMPEG", str(Path.home() / "workspace/nox-cam/bin/ffmpeg"))
NODE = os.environ.get("TAPO_ROOM_NODE", "/opt/homebrew/opt/node@24/bin/node")
NOX_CAM = Path(os.environ.get("TAPO_ROOM_NOX_CAM", Path.home() / "workspace/nox-cam"))
WORK = Path(os.environ.get("TAPO_ROOM_WORK", Path.home() / ".config/hey-nox/tapo-room"))  # LaunchAgents are denied /Volumes/Work (TCC)
COOLDOWN_S = float(os.environ.get("TAPO_COOLDOWN_S", "0.8"))
STALL_S = float(os.environ.get("TAPO_ROOM_STALL_S", "10"))
GAIN = float(os.environ.get("TAPO_ROOM_GAIN", "1.0"))
SPEAKER_LOCK = Path("/tmp/hey-nox-tapo-speaker.lock")  # one camera speaker plays at a time, house-wide
ARBITRATE_S = float(os.environ.get("TAPO_ARBITRATE_S", "0.6"))  # candidates this close together compete
ARBITRATE_MAX_S = float(os.environ.get("TAPO_ARBITRATE_MAX_S", "4"))  # longest wait for a competing clip to decide
LOG = Path(os.environ.get("TAPO_ROOM_LOG", Path.home() / "Library/Logs/hey-nox-tapo.log"))
CLIP_DIR = os.environ.get("HEYNOX_CLIP_DIR")
LAUNCHER = voice.REPO / "install/hey-nox"
SILENCE = b"\x00" * CHUNK


LOG_ROOM = threading.local()


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} tapo[{getattr(LOG_ROOM, 'camera', CAMERA)}] {msg}"
    print(line, flush=True)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a") as f:
            f.write(line + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- audio input

class CameraAudio:
    """ffmpeg decoding the camera's RTSP audio to 24 kHz PCM16 mono, reconnecting on any hiccup."""

    def __init__(self, camera: str):
        self.url = f"{RTSP_BASE}/{camera}"
        self.proc: subprocess.Popen | None = None
        self.reconnects = 0
        self.backoff = 1.0

    def _start(self) -> None:
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-loglevel", "error", "-rtsp_transport", "tcp",
               "-allowed_media_types", "audio", "-timeout", "5000000", "-i", self.url,
               "-vn", "-ac", "1"]
        if GAIN != 1.0:
            cmd += ["-af", f"volume={GAIN}"]
        cmd += ["-ar", "24000", "-f", "s16le", "-"]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL)
        self.started = time.time()

    def _stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            try:
                self.proc.wait(2)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None

    def chunks(self):
        """Yields 100 ms chunks forever."""
        while True:
            if self.proc is None:
                try:
                    self._start()
                    log(f"audio: connected to {self.url}")
                except OSError as exc:
                    log(f"audio: cannot start ffmpeg ({exc!r}); retry in {self.backoff:.0f}s")
                    time.sleep(self.backoff)
                    self.backoff = min(self.backoff * 2, 30)
                    continue
            data = self._read_chunk()
            if data is None:
                self.reconnects += 1
                self._stop()
                wait = 1.0 if time.time() - self.started > 30 else self.backoff
                log(f"audio: stream ended or stalled; reconnecting in {wait:.0f}s (reconnect #{self.reconnects})")
                time.sleep(wait)
                self.backoff = min(self.backoff * 2, 30)
                yield SILENCE
                continue
            self.backoff = 1.0
            yield data

    def _read_chunk(self) -> bytes | None:
        assert self.proc and self.proc.stdout
        fd = self.proc.stdout.fileno()
        buf = b""
        deadline = time.time() + STALL_S
        import select
        while len(buf) < CHUNK:
            left = deadline - time.time()
            if left <= 0:
                return None
            ready, _, _ = select.select([fd], [], [], left)
            if not ready:
                return None
            part = os.read(fd, CHUNK - len(buf))
            if not part:
                return None
            buf += part
        return buf


# ---------------------------------------------------------------- mic fan-out to the conversation

class MicHub:
    """Serves the live (gate-applied) camera audio to the conversation process over a unix socket."""

    def __init__(self, path: str):
        self.path = path
        self.clients: list[socket.socket] = []
        self.lock = threading.Lock()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.srv.bind(path)
        os.chmod(path, 0o600)
        self.srv.listen(4)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            c.setblocking(False)
            with self.lock:
                self.clients.append(c)

    def broadcast(self, chunk: bytes) -> None:
        with self.lock:
            keep = []
            for c in self.clients:
                try:
                    c.sendall(chunk)
                    keep.append(c)
                except BlockingIOError:
                    keep.append(c)  # slow reader: drop this chunk for it
                except OSError:
                    c.close()
            self.clients = keep

    def client_count(self) -> int:
        with self.lock:
            return len(self.clients)


# ---------------------------------------------------------------- camera speaker

def mute_state() -> dict:
    try:
        with urllib.request.urlopen("http://127.0.0.1:8091/api/announce/mute", timeout=3) as r:
            return json.loads(r.read() or b"{}")
    except Exception:  # noqa: BLE001
        return {}


def speaker_muted(camera: str) -> bool:
    st = mute_state()
    if st.get("muted"):
        return True
    cams = ((st.get("outputs") or {}).get("cameras") or {})
    return cams.get(camera) is False


def play_on_camera(camera: str, wav: Path, gate: "Gate", label: str) -> bool:
    """Play a WAV on one camera speaker through nox-cam's camera-speakers module. Blocks until done."""
    if speaker_muted(camera):
        log(f"speaker: house announcements muted; not playing {label}")
        return False
    lockf = open(SPEAKER_LOCK, "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        gate.begin()
        t0 = time.time()
        env = dict(os.environ, NOX_CAM_DIR=str(NOX_CAM))
        js = ("const cs=require(process.env.NOX_CAM_DIR + '/camera-speakers.js');"
              "cs.playAnnouncementOnCameras(process.argv[2], {camera: process.argv[1]})"
              ".then(r => { console.log(JSON.stringify(r)); process.exit((r.results||[]).some(x => x.ok) ? 0 : 1); })"
              ".catch(e => { console.error(String(e && e.message || e)); process.exit(1); });")
        try:
            p = subprocess.run([NODE, "-e", js, camera, str(wav)], capture_output=True, text=True,
                               timeout=60, env=env)
            ok = p.returncode == 0
            detail = (p.stdout or p.stderr).strip()[:200]
        except subprocess.TimeoutExpired:
            ok, detail = False, "timeout"
        log(f"speaker: {label} {'played' if ok else 'FAILED'} on {camera} in {time.time() - t0:.1f}s {detail}")
        return ok
    finally:
        gate.end()
        fcntl.flock(lockf, fcntl.LOCK_UN)
        lockf.close()


class Gate:
    """Self-mute state: busy while the camera speaker plays the chime, then a cooldown.

    The conversation writes its own reply playback state to a separate file (<gate>.session.json),
    so the two processes never overwrite each other.
    """

    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.busy = 0
        self.until = 0.0
        self.session_path = path.with_suffix(".session.json")
        self.write()

    def write(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"busy": self.busy > 0, "until": self.until}))
        tmp.replace(self.path)

    def begin(self) -> None:
        with self.lock:
            self.busy += 1
            self.write()

    def end(self) -> None:
        with self.lock:
            self.busy = max(0, self.busy - 1)
            self.until = time.time() + COOLDOWN_S
            self.write()

    def closed(self) -> bool:
        try:
            st = json.loads(self.session_path.read_text())
        except (OSError, ValueError, AttributeError):
            st = {}
        with self.lock:
            return self.busy > 0 or bool(st.get("busy")) or time.time() < max(self.until, float(st.get("until") or 0))


def make_chime(path: Path) -> None:
    """Two short rising tones (880 Hz, 1318 Hz), 24 kHz PCM16 WAV."""
    import math
    rate = 24000
    frames = bytearray()
    for freq, dur in ((880.0, 0.12), (1318.5, 0.18)):
        n = int(rate * dur)
        for i in range(n):
            env = min(1.0, i / 200, (n - i) / 600)
            frames += int(9000 * env * math.sin(2 * math.pi * freq * i / rate)).to_bytes(2, "little", signed=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(frames))


def mic_sock_path(camera: str) -> str:
    return f"/tmp/hey-nox-tapo-{camera}.sock"


def chime_gate_path(camera: str) -> Path:
    return Path(f"/tmp/hey-nox-tapo-{camera}.gate.json")


def session_gate_path(camera: str) -> Path:
    return Path(f"/tmp/hey-nox-tapo-{camera}.gate.session.json")


HOUSE_GATE = Path("/tmp/hey-nox-tapo-house.gate.json")


# ---------------------------------------------------------------- conversation

def session_env(camera: str) -> dict:
    env = dict(os.environ)
    env["HEYNOX_TAPO_ROOM"] = camera
    env["HEYNOX_TAPO_MIC_SOCK"] = mic_sock_path(camera)
    env["HEYNOX_TAPO_GATE"] = str(session_gate_path(camera))
    env["HEYNOX_TAPO_SPEAKER_LOCK"] = str(SPEAKER_LOCK)
    env["HEYNOX_TAPO_HOUSE_GATE"] = str(HOUSE_GATE)
    env["HEYNOX_LOG"] = str(LOG)
    env["HEYNOX_OUTBOX"] = str(WORK / camera / "outbox")  # finished jobs are not announced from the camera prototype
    return env


def prewarm(camera: str) -> subprocess.Popen:
    return subprocess.Popen([str(LAUNCHER), "--once", "--heard-stdin"], stdin=subprocess.PIPE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=session_env(camera))


def close_stdin(p: subprocess.Popen | None) -> None:
    if p is None or p.stdin is None:
        return
    try:
        p.stdin.close()
    except (BrokenPipeError, ValueError, OSError):
        pass
    p.stdin = None


def answer(proc: subprocess.Popen | None, text: str, speech_end: float, camera: str, vosk: str) -> subprocess.Popen:
    line = (json.dumps({"text": text, "speech_end": round(speech_end, 3), "vosk": vosk}) + "\n").encode()
    for p in (proc, None):
        p = p or prewarm(camera)
        try:
            p.stdin.write(line); p.stdin.flush()
            close_stdin(p)
            return p
        except (BrokenPipeError, ValueError, OSError, AttributeError):
            close_stdin(p)
    return p




# ---------------------------------------------------------------- bare "Hey Nox"

# The camera's phone-grade mic makes xAI speech to text write a bare "Hey Nox" as
# "Hey, no." (kitchen, 2026-12-24 18:44:42: spotter 'hey knox', clip 'Hey, no.', ignored).
# Only a transcript that is nothing but a greeting plus a "no"-sound counts, and only when
# the local grammar spotter heard the wake phrase in the same clip.
BARE_NEAR_MISS = re.compile(
    r"^(?:(?:hey|hay|hi|hello|okay|ok) )?(?:no|know|now|no(?:pe)?|nose|noe)$"
)


def bare_near_miss(transcript: str, spotter_hit: bool) -> bool:
    """A bare wake the strong transcript spelled as "Hey, no." (or "No.", "Hey now")."""
    if not spotter_hit:
        return False
    t = " ".join(re.sub(r"[^\w\s]", " ", transcript.lower()).split())
    return bool(t) and bool(BARE_NEAR_MISS.match(t))


# ---------------------------------------------------------------- arbitration

def pick_winner(cands: list[dict]) -> dict:
    """Loudest room wins. Each candidate: {"camera", "level", ...}; ties keep the earliest."""
    return max(cands, key=lambda c: (c["level"], -c["candidate_at"]))


def speech_level(chunks: list[bytes]) -> float:
    """How loud the wake sounded: the loudest 300 ms of the clip (RMS), robust to clip length."""
    if not chunks:
        return 0.0
    best = 0.0
    for i in range(0, len(chunks), 1):
        window = b"".join(chunks[i:i + 3])
        best = max(best, rms(window))
    return best


# ---------------------------------------------------------------- rooms

class Room:
    def __init__(self, camera: str, model):
        self.camera = camera
        (WORK / camera).mkdir(parents=True, exist_ok=True)
        self.audio = CameraAudio(camera)
        self.q: queue.Queue[bytes] = queue.Queue(maxsize=100)
        self.hub = MicHub(mic_sock_path(camera))
        self.gate = Gate(chime_gate_path(camera))
        self.session_gate = session_gate_path(camera)
        self.det, self.spot = Detector(model), Spotter(model)
        self.pool = concurrent.futures.ThreadPoolExecutor(1)
        self.ring: collections.deque[bytes] = collections.deque(maxlen=int(PREROLL_S * 10))
        self.clip: Clip | None = None
        self.clip_spot = False
        self.candidate_at = 0.0
        self.waiting: subprocess.Popen | None = None
        self.quiet_until = 0.0
        self.frames = 0
        self.peak = 0.0
        self.level_peak = 0.0  # loudest chunk since the last status write
        self.gated_chunks = 0
        self.candidates = 0
        self.chime = WORK / camera / "chime.wav"
        make_chime(self.chime)
        threading.Thread(target=self._reader, daemon=True, name=f"audio-{camera}").start()

    def _reader(self) -> None:
        LOG_ROOM.camera = self.camera
        for chunk in self.audio.chunks():
            try:
                self.q.put(chunk, timeout=2)
            except queue.Full:
                try:
                    self.q.get_nowait()
                except queue.Empty:
                    pass

    def reset(self) -> None:
        self.det.reset(); self.spot.reset()


def read_gate(path: Path) -> tuple[bool, float]:
    try:
        st = json.loads(path.read_text())
        return bool(st.get("busy")), float(st.get("until") or 0)
    except (OSError, ValueError, AttributeError):
        return False, 0.0


class House:
    """Cross-room state: one conversation at a time, and every room muted while any camera speaker plays."""

    def __init__(self, rooms: list[Room]):
        self.rooms = rooms
        self.session: subprocess.Popen | None = None
        self.session_room: Room | None = None
        self.session_started = 0.0
        self.sessions = 0
        self.pending: list[dict] = []  # confirmed wakes waiting for the arbitration window
        self.pending_since = 0.0

    def playback_closed(self) -> bool:
        now = time.time()
        for r in self.rooms:
            if r.gate.closed():
                return True
            busy, until = read_gate(r.session_gate)
            if busy or now < until:
                return True
        return False

    def write_house_gate(self, closed: bool) -> None:
        try:
            HOUSE_GATE.write_text(json.dumps({"busy": closed or self.session is not None, "until": 0}))
        except OSError:
            pass


def start_chime(room: Room) -> None:
    def run() -> None:
        LOG_ROOM.camera = room.camera
        play_on_camera(room.camera, room.chime, room.gate, "wake chime")
    threading.Thread(target=run, daemon=True).start()


def process_chunk(room: Room, house: House, chunk: bytes, model) -> None:
    LOG_ROOM.camera = room.camera
    room.frames += 1
    now = time.time()
    closed = house.playback_closed()
    heard = SILENCE if closed else chunk
    if closed:
        room.gated_chunks += 1
    room.hub.broadcast(heard)
    level = rms(chunk)
    room.peak = max(room.peak, level)
    room.level_peak = max(room.level_peak, level)

    if house.session is not None:
        return
    room.ring.append(heard)
    if closed:
        if room.clip is not None:
            room.clip.add(SILENCE)
        return
    if room.clip is not None:
        room.det.feed(heard)
        room.clip.add(heard)
        out = room.clip.poll(now, room.det.ended)
        if out is None:
            return
        room.clip.stream.close()
        end = now if out.end_s is None else room.clip.t_first + out.end_s
        kind, text = out.kind, out.text
        if kind != "answer" and bare_near_miss(text, room.clip_spot):
            log(f"wake: bare wake heard as {text!r}; treating it as \"Hey Nox.\"")
            kind, text = "answer", "Hey Nox."
        log(f"wake: {kind} {text!r} (from {out.via or '-'}, vosk {room.det.heard!r}, "
            f"{len(room.clip.chunks) * CHUNK_S:.1f}s clip, decided {now - end:.2f}s after end of speech)")
        if CLIP_DIR:
            save_wav(Path(CLIP_DIR) / f"{time.strftime('%Y%m%d-%H%M%S')}-{room.camera}-{kind}.wav",
                     b"".join(room.clip.chunks))
        if kind == "answer":
            said = addressed(text)
            if said != text:
                log(f"wake: forwarding {said!r}")
            if not house.pending:
                house.pending_since = now
            house.pending.append({"camera": room.camera, "room": room, "said": said, "end": end,
                                  "vosk": room.det.heard, "waiting": room.waiting,
                                  "level": speech_level(room.clip.chunks), "candidate_at": room.candidate_at,
                                  "decided_at": now})
            room.waiting = None
        else:
            close_stdin(room.waiting)
            room.waiting = None
            if kind == "handoff":
                log("wake: no transcript available; clip dropped on the camera path")
        room.clip = None
        room.reset()
        return
    if now < room.quiet_until:
        return
    hit = room.det.feed(heard)
    spot_hit = room.spot.feed(heard)
    if len(room.det.final_text.split()) >= 2 and not spot_hit:
        log(f"wake: heard {room.det.final_text[:100]!r} (no wake phrase)")
    if hit or spot_hit:
        room.candidates += 1
        log(f"wake: candidate (vosk {room.det.heard!r}, spotter {spot_hit!r}, mic rms {level:.0f}); capturing")
        utt = max(room.det.utt_len, room.spot.utt_len)
        take = min(len(room.ring), max(utt + int(LEAD_S * 10) + 1, int(MIN_PREROLL_S * 10)))
        preroll = list(room.ring)[-take:]
        from .wake import open_stream, transcribe
        room.clip = Clip(preroll, t_first=now + CHUNK_S - len(preroll) * CHUNK_S, stream=open_stream(preroll),
                         transcribe=transcribe, pool=room.pool)
        room.clip_spot = bool(spot_hit)
        room.candidate_at = now
        room.waiting = prewarm(room.camera)


def competing_clip_open(house: House, first_candidate: float) -> bool:
    for r in house.rooms:
        if r.clip is not None and abs(r.candidate_at - first_candidate) <= ARBITRATE_S + 1.0:
            return True
    return False


def arbitrate(house: House, now: float) -> None:
    if not house.pending or house.session is not None:
        return
    first = min(c["candidate_at"] for c in house.pending)
    waited = now - house.pending_since
    if waited < ARBITRATE_S:
        return
    if competing_clip_open(house, first) and waited < ARBITRATE_MAX_S:
        return
    group = [c for c in house.pending if abs(c["candidate_at"] - first) <= ARBITRATE_S + 1.0]
    rest = [c for c in house.pending if c not in group]
    winner = pick_winner(group)
    for c in group:
        if c is winner:
            continue
        LOG_ROOM.camera = c["camera"]
        log(f"arbitration: suppressed; {winner['camera']} heard it louder "
            f"({c['level']:.0f} vs {winner['level']:.0f})")
        close_stdin(c["waiting"])
    room = winner["room"]
    LOG_ROOM.camera = room.camera
    if len(group) > 1:
        log("arbitration: won (" + ", ".join(f"{c['camera']} {c['level']:.0f}" for c in group) + ")")
    start_chime(room)
    house.session = answer(winner["waiting"], winner["said"], winner["end"], room.camera, winner["vosk"])
    house.session_room = room
    house.session_started = now
    house.sessions += 1
    log(f"session started for {room.camera}")
    house.pending = rest
    house.pending_since = now


def check_session(house: House, now: float) -> None:
    s = house.session
    if s is None:
        return
    if s.poll() is not None:
        room = house.session_room
        LOG_ROOM.camera = room.camera
        log(f"session finished (status {s.returncode}, {now - house.session_started:.1f}s)")
        close_stdin(s)
        house.session = None
        house.session_room = None
        for r in house.rooms:
            r.reset(); r.ring.clear()
            r.quiet_until = now + REFRACTORY_S
            if r.clip is not None:
                r.clip.stream.close(); r.clip = None
            close_stdin(r.waiting); r.waiting = None
        for c in house.pending:
            close_stdin(c["waiting"])
        house.pending = []
    elif now - house.session_started > SESSION_MAX_S:
        LOG_ROOM.camera = house.session_room.camera
        log("session overran; killing it")
        s.kill()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cameras", default=os.environ.get("TAPO_ROOM_CAMERAS", ",".join(TAPO_CAMERAS)))
    ap.add_argument("--camera", help="one camera (kept for the single-room prototype)")
    a = ap.parse_args()
    cameras = [a.camera] if a.camera else [c.strip() for c in a.cameras.split(",") if c.strip()]
    unknown = [c for c in cameras if c not in TAPO_CAMERAS]
    if unknown:
        print(f"unknown Tapo camera(s): {unknown}; known: {TAPO_CAMERAS}", file=sys.stderr)
        return 2
    WORK.mkdir(parents=True, exist_ok=True)
    SetLogLevel(-1)
    LOG_ROOM.camera = "all"
    log(f"startup: begin ({', '.join(cameras)})")
    model = load_model(sys.stdin.buffer, from_stdin=False)
    log("startup: model loaded")
    if model is None:
        return 1
    rooms = [Room(c, model) for c in cameras]
    house = House(rooms)
    status = WORK / "status.json"
    last_status = last_beat = time.time()
    log(f"listening on {len(rooms)} cameras (arbitration {ARBITRATE_S}s, cooldown {COOLDOWN_S}s)")
    while True:
        got = False
        for room in rooms:
            for _ in range(20):
                try:
                    chunk = room.q.get_nowait()
                except queue.Empty:
                    break
                got = True
                try:
                    process_chunk(room, house, chunk, model)
                except Exception as exc:  # noqa: BLE001 - keep listening no matter what
                    LOG_ROOM.camera = room.camera
                    log(f"loop error {exc!r}; carrying on")
        now = time.time()
        try:
            check_session(house, now)
            arbitrate(house, now)
            house.write_house_gate(house.playback_closed())
        except Exception as exc:  # noqa: BLE001
            log(f"house error {exc!r}; carrying on")
        if now - last_status > 5:
            data = {"ts": now, "sessions": house.sessions, "in_session": house.session_room.camera if house.session_room else None,
                    "rooms": {}}
            for r in rooms:
                data["rooms"][r.camera] = {
                    "frames": r.frames, "peak_rms": round(r.peak, 1), "recent_peak_rms": round(r.level_peak, 1),
                    "queued": r.q.qsize(), "reconnects": r.audio.reconnects, "candidates": r.candidates,
                    "gated_chunks": r.gated_chunks, "mic_clients": r.hub.client_count()}
                r.level_peak = 0.0
            try:
                status.write_text(json.dumps(data))
            except OSError:
                pass
            last_status = now
        if now - last_beat > 600:
            LOG_ROOM.camera = "all"
            log("alive: " + ", ".join(f"{r.camera} {r.frames}f peak {r.peak:.0f} cand {r.candidates} rc {r.audio.reconnects}"
                                      for r in rooms) + f"; {house.sessions} sessions")
            for r in rooms:
                r.peak = 0.0
            last_beat = now
        if not got:
            time.sleep(0.01)


def _stop_ffmpeg() -> None:
    out = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
    for pid in out:
        try:
            os.kill(int(pid), signal.SIGKILL)
        except (ProcessLookupError, ValueError):
            pass


if __name__ == "__main__":
    import atexit
    atexit.register(_stop_ffmpeg)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    sys.exit(main())
