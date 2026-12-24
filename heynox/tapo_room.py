"""Room-aware "Hey Nox" on one Tapo camera (prototype).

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

    python -m heynox.tapo_room [--camera kitchen]
"""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import fcntl
import json
import os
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

CAMERA = os.environ.get("TAPO_ROOM_CAMERA", "kitchen")
RTSP_BASE = os.environ.get("TAPO_ROOM_RTSP", "rtsp://127.0.0.1:8080")
FFMPEG = os.environ.get("TAPO_ROOM_FFMPEG", str(Path.home() / "workspace/nox-cam/bin/ffmpeg"))
NODE = os.environ.get("TAPO_ROOM_NODE", "/opt/homebrew/opt/node@24/bin/node")
NOX_CAM = Path(os.environ.get("TAPO_ROOM_NOX_CAM", Path.home() / "workspace/nox-cam"))
WORK = Path(os.environ.get("TAPO_ROOM_WORK", Path.home() / ".config/hey-nox/tapo-room"))  # LaunchAgents are denied /Volumes/Work (TCC)
COOLDOWN_S = float(os.environ.get("TAPO_COOLDOWN_S", "0.8"))
STALL_S = float(os.environ.get("TAPO_ROOM_STALL_S", "10"))
GAIN = float(os.environ.get("TAPO_ROOM_GAIN", "1.0"))
MIC_SOCK = os.environ.get("HEYNOX_TAPO_MIC_SOCK", "")  # set in main
GATE = Path(os.environ.get("HEYNOX_TAPO_GATE", ""))  # set in main
SPEAKER_LOCK = Path(os.environ.get("HEYNOX_TAPO_SPEAKER_LOCK", ""))  # set in main
STATUS = Path(os.environ.get("TAPO_ROOM_STATUS", ""))  # set in main
LOG = Path(os.environ.get("TAPO_ROOM_LOG", Path.home() / "Library/Logs/hey-nox-tapo.log"))
CLIP_DIR = os.environ.get("HEYNOX_CLIP_DIR")
LAUNCHER = voice.REPO / "install/hey-nox"
SILENCE = b"\x00" * CHUNK


def log(msg: str) -> None:
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} tapo[{CAMERA}] {msg}"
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


# ---------------------------------------------------------------- conversation

def session_env(camera: str) -> dict:
    env = dict(os.environ)
    env["HEYNOX_TAPO_ROOM"] = camera
    env["HEYNOX_TAPO_MIC_SOCK"] = MIC_SOCK
    env["HEYNOX_TAPO_GATE"] = str(GATE.with_suffix(".session.json"))
    env["HEYNOX_TAPO_SPEAKER_LOCK"] = str(SPEAKER_LOCK)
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


# ---------------------------------------------------------------- main loop

def main() -> int:
    global CAMERA, MIC_SOCK, GATE, SPEAKER_LOCK, STATUS
    ap = argparse.ArgumentParser()
    ap.add_argument("--camera", default=CAMERA)
    a = ap.parse_args()
    CAMERA = a.camera
    room = WORK / CAMERA
    room.mkdir(parents=True, exist_ok=True)
    MIC_SOCK = os.environ.get("HEYNOX_TAPO_MIC_SOCK") or f"/tmp/hey-nox-tapo-{CAMERA}.sock"
    GATE = Path(os.environ.get("HEYNOX_TAPO_GATE") or f"/tmp/hey-nox-tapo-{CAMERA}.gate.json")
    SPEAKER_LOCK = Path(os.environ.get("HEYNOX_TAPO_SPEAKER_LOCK") or f"/tmp/hey-nox-tapo-{CAMERA}.speaker.lock")
    STATUS = Path(os.environ.get("TAPO_ROOM_STATUS") or room / "status.json")
    os.environ["HEYNOX_TAPO_GATE"] = str(GATE)
    SetLogLevel(-1)
    os.environ.update({k: v for k, v in session_env(CAMERA).items() if k.startswith("HEYNOX_TAPO")})

    log("startup: begin")
    src = CameraAudio(CAMERA)
    feed = src.chunks()
    model = load_model(sys.stdin.buffer, from_stdin=False)
    log("startup: model loaded")
    if model is None:
        return 1
    chime = room / "chime.wav"
    make_chime(chime)
    log("startup: chime ready")
    hub = MicHub(MIC_SOCK)
    log("startup: mic hub ready")
    gate = Gate(GATE)
    det, spot = Detector(model), Spotter(model)
    pool = concurrent.futures.ThreadPoolExecutor(1)
    ring: collections.deque[bytes] = collections.deque(maxlen=int(PREROLL_S * 10))
    clip: Clip | None = None
    waiting: subprocess.Popen | None = None
    session: subprocess.Popen | None = None
    session_started = 0.0
    quiet_until = 0.0
    sessions = 0
    frames = 0
    peak = 0.0
    last_status = last_beat = time.time()
    gated_chunks = 0
    log(f"listening on camera {CAMERA} via {src.url} (cooldown {COOLDOWN_S}s, mic socket {MIC_SOCK})")

    def start_chime() -> None:
        threading.Thread(target=play_on_camera, args=(CAMERA, chime, gate, "wake chime"), daemon=True).start()

    for chunk in feed:
        frames += 1
        try:
            now = time.time()
            closed = gate.closed()
            heard = SILENCE if closed else chunk
            if closed:
                gated_chunks += 1
            hub.broadcast(heard)
            level = rms(chunk)
            peak = max(peak, level)
            if now - last_status > 5:
                STATUS.write_text(json.dumps({
                    "ts": now, "camera": CAMERA, "frames": frames, "peak_rms_chunk": round(peak, 1),
                    "last_rms": round(level, 1), "gated": closed, "gated_chunks": gated_chunks,
                    "reconnects": src.reconnects, "in_session": session is not None, "sessions": sessions,
                    "mic_clients": hub.client_count()}))
                last_status = now
            if now - last_beat > 600:
                log(f"alive: {frames} frames, peak rms {peak:.0f} in last 10 min, {sessions} sessions, "
                    f"{src.reconnects} reconnects")
                peak, last_beat = 0.0, now

            if session is not None:
                if session.poll() is not None:
                    log(f"session finished (status {session.returncode}, {now - session_started:.1f}s)")
                    close_stdin(session)
                    session, quiet_until = None, now + REFRACTORY_S
                    det.reset(); spot.reset(); ring.clear()
                elif now - session_started > SESSION_MAX_S:
                    log("session overran; killing it")
                    session.kill()
                continue

            ring.append(heard)
            if closed:
                if clip is not None:  # don't let our own chime/reply into the clip
                    clip.add(SILENCE)
                continue
            if clip is not None:
                det.feed(heard)
                clip.add(heard)
                out = clip.poll(now, det.ended)
                if out is None:
                    continue
                clip.stream.close()
                end = now if out.end_s is None else clip.t_first + out.end_s
                log(f"wake: {out.kind} {out.text!r} (from {out.via or '-'}, vosk {det.heard!r}, "
                    f"{len(clip.chunks) * CHUNK_S:.1f}s clip, decided {now - end:.2f}s after end of speech)")
                if CLIP_DIR:
                    save_wav(Path(CLIP_DIR) / f"{time.strftime('%Y%m%d-%H%M%S')}-{CAMERA}-{out.kind}.wav",
                             b"".join(clip.chunks))
                if out.kind == "answer":
                    said = addressed(out.text)
                    if said != out.text:
                        log(f"wake: forwarding {said!r}")
                    start_chime()
                    session = answer(waiting, said, end, CAMERA, det.heard)
                else:
                    close_stdin(waiting)
                    if out.kind == "handoff":
                        start_chime()
                        log("wake: no transcript available; handing the clip audio to a camera session")
                        session = subprocess.Popen([str(LAUNCHER), "--once", "--preroll-stdin"],
                                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                                   stderr=subprocess.DEVNULL, env=session_env(CAMERA))
                        try:
                            session.stdin.write(b"".join(from_wake(model, clip.chunks))); session.stdin.flush()
                        except (BrokenPipeError, ValueError, OSError, AttributeError):
                            pass
                if session is not None:
                    session_started = time.time(); sessions += 1
                    log(f"session started for {CAMERA}")
                clip = waiting = None
                det.reset(); spot.reset()
                continue
            if now < quiet_until:
                continue
            hit = det.feed(heard)
            spot_hit = spot.feed(heard)
            if len(det.final_text.split()) >= 2 and not spot_hit:
                log(f"wake: heard {det.final_text[:100]!r} (no wake phrase)")
            if hit or spot_hit:
                log(f"wake: candidate (vosk {det.heard!r}, spotter {spot_hit!r}, mic rms {level:.0f}); capturing")
                utt = max(det.utt_len, spot.utt_len)
                take = min(len(ring), max(utt + int(LEAD_S * 10) + 1, int(MIN_PREROLL_S * 10)))
                preroll = list(ring)[-take:]
                from .wake import open_stream, transcribe
                clip = Clip(preroll, t_first=now + CHUNK_S - len(preroll) * CHUNK_S, stream=open_stream(preroll),
                            transcribe=transcribe, pool=pool)
                waiting = prewarm(CAMERA)
        except Exception as exc:  # noqa: BLE001
            log(f"loop error {exc!r}; carrying on")
            time.sleep(0.05)
    return 0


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
