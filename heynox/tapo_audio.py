"""Audio backend for a Hey Nox conversation held in a Tapo camera's room.

Selected by HEYNOX_TAPO_ROOM=<camera> (set by heynox.tapo_room for the sessions it starts).

Microphone: 24 kHz PCM16 mono from the room listener's unix socket
(HEYNOX_TAPO_MIC_SOCK). The listener already replaces audio with silence while the
camera speaker plays and for the cooldown after, so Nox does not hear itself.
Speaker: reply audio is collected per response and, when the response's audio is
complete, written to a WAV and played on that camera's speaker through nox-cam's
camera-speakers module. speaking stays true until playback ends.
"""
from __future__ import annotations

import asyncio
import fcntl
import json
import os
import socket
import subprocess
import threading
import time
import urllib.request
import wave
from pathlib import Path

RATE = 24000
CHUNK = RATE // 10 * 2


class TapoRoomAudio:
    vp_active = False

    def __init__(self, camera: str, *, log=print):
        self.camera, self.log = camera, log
        self.sock_path = os.environ.get("HEYNOX_TAPO_MIC_SOCK", f"/tmp/hey-nox-tapo-{camera}.sock")
        self.gate_path = Path(os.environ.get("HEYNOX_TAPO_GATE", f"/tmp/hey-nox-tapo-{camera}.gate.json"))
        self.lock_path = Path(os.environ.get("HEYNOX_TAPO_SPEAKER_LOCK", f"/tmp/hey-nox-tapo-{camera}.speaker.lock"))
        self.work = Path(os.environ.get("TAPO_ROOM_WORK", str(Path.home() / ".config/hey-nox/tapo-room"))) / camera
        self.cooldown = float(os.environ.get("TAPO_COOLDOWN_S", "0.8"))
        self.node = os.environ.get("TAPO_ROOM_NODE", "/opt/homebrew/opt/node@24/bin/node")
        self.nox_cam = os.environ.get("TAPO_ROOM_NOX_CAM", str(Path.home() / "workspace/nox-cam"))
        self.drained = asyncio.Event()
        self.drained.set()
        self.buf = bytearray()
        self.playing = False
        self.sock: socket.socket | None = None
        self.n = 0

    @property
    def speaking(self) -> bool:
        return self.playing or bool(self.buf)

    async def start(self) -> None:
        self.work.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(self._connect)
        self.log(f"tapo room audio: mic from {self.sock_path}, speaker {self.camera}")

    def _connect(self) -> None:
        for _ in range(50):
            try:
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                s.connect(self.sock_path)
                s.setblocking(False)
                self.sock = s
                return
            except OSError:
                time.sleep(0.1)
        self.log(f"tapo room audio: cannot connect to mic socket {self.sock_path}; follow-ups will not be heard")

    async def frames(self):
        buf = b""
        loop = asyncio.get_running_loop()
        while True:
            if self.sock is None:
                await asyncio.sleep(0.1)
                yield b"\x00" * CHUNK
                continue
            try:
                data = await asyncio.wait_for(loop.sock_recv(self.sock, 65536), 5)
                if not data:
                    self.sock.close(); self.sock = None
                    await asyncio.to_thread(self._connect)
                    continue
                buf += data
            except asyncio.TimeoutError:
                yield b"\x00" * CHUNK
                continue
            while len(buf) >= CHUNK:
                yield buf[:CHUNK]
                buf = buf[CHUNK:]

    async def discard_backlog(self) -> None:
        return

    def play(self, pcm: bytes) -> None:
        if pcm:
            self.buf += pcm
            self.drained.clear()

    def flush(self) -> None:
        self.buf.clear()

    def end_utterance(self) -> None:
        """The response's audio is complete: send what was collected to the camera speaker."""
        if self.playing or not self.buf:
            if not self.buf and not self.playing:
                self.drained.set()
            return
        pcm = bytes(self.buf)
        self.buf.clear()
        self.playing = True
        self.drained.clear()
        loop = asyncio.get_running_loop()

        def done() -> None:
            self.playing = False
            if self.buf:  # another response finished while this one played
                self.end_utterance()
            else:
                self.drained.set()

        def work() -> None:
            try:
                self._play_wav(pcm)
            except Exception as exc:  # noqa: BLE001
                self.log(f"tapo room audio: reply playback failed {exc!r}")
            finally:
                loop.call_soon_threadsafe(done)

        threading.Thread(target=work, daemon=True).start()

    def _gate(self, busy: bool) -> None:
        try:
            until = 0.0 if busy else time.time() + self.cooldown
            tmp = self.gate_path.with_suffix(".session.tmp")
            tmp.write_text(json.dumps({"busy": busy, "until": until}))
            tmp.replace(self.gate_path)
        except OSError:
            pass

    def _muted(self) -> bool:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8091/api/announce/mute", timeout=3) as r:
                st = json.loads(r.read() or b"{}")
        except Exception:  # noqa: BLE001
            return False
        if st.get("muted"):
            return True
        return ((st.get("outputs") or {}).get("cameras") or {}).get(self.camera) is False

    def _play_wav(self, pcm: bytes) -> None:
        self.n += 1
        wav = self.work / f"reply-{os.getpid()}-{self.n}.wav"
        with wave.open(str(wav), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE); w.writeframes(pcm)
        secs = len(pcm) / (RATE * 2)
        if self._muted():
            self.log(f"tapo room audio: announcements muted; reply ({secs:.1f}s) not played on {self.camera}")
            wav.unlink(missing_ok=True)
            return
        lockf = open(self.lock_path, "a+")
        try:
            fcntl.flock(lockf, fcntl.LOCK_EX)  # waits for the wake chime to finish
            self._gate(True)
            t0 = time.time()
            js = ("const cs=require(process.env.NOX_CAM_DIR + '/camera-speakers.js');"
                  "cs.playAnnouncementOnCameras(process.argv[2], {camera: process.argv[1]})"
                  ".then(r => { console.log(JSON.stringify(r)); process.exit((r.results||[]).some(x => x.ok) ? 0 : 1); })"
                  ".catch(e => { console.error(String(e && e.message || e)); process.exit(1); });")
            p = subprocess.run([self.node, "-e", js, self.camera, str(wav)], capture_output=True, text=True,
                               timeout=90, env=dict(os.environ, NOX_CAM_DIR=self.nox_cam))
            self.log(f"tapo room audio: reply ({secs:.1f}s) {'played' if p.returncode == 0 else 'FAILED'} on "
                     f"{self.camera} in {time.time() - t0:.1f}s {(p.stdout or p.stderr).strip()[:200]}")
        finally:
            self._gate(False)
            fcntl.flock(lockf, fcntl.LOCK_UN)
            lockf.close()
            wav.unlink(missing_ok=True)

    async def close(self) -> None:
        if self.buf and not self.playing:  # session ended before response.done
            pcm = bytes(self.buf); self.buf.clear()
            await asyncio.to_thread(self._play_wav, pcm)
        deadline = time.time() + 60
        while self.playing and time.time() < deadline:
            await asyncio.sleep(0.1)
        if self.sock:
            self.sock.close()
