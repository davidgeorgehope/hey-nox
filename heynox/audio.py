"""Audio I/O for a voice session.

HelperAudio drives the Swift `nox-audio` helper (macOS voice processing, so the
mic hears the room minus Nox's own voice). SimulatedAudio feeds TTS utterances
in place of the mic and writes Nox's speech to a wav, for silent end-to-end runs.
Both expose: frames() async iterator of 100 ms PCM16 24 kHz mic chunks,
play(pcm), flush(), speaking, drained (asyncio.Event), close().
"""
from __future__ import annotations

import asyncio
import json
import struct
import subprocess
import tempfile
import time
import wave
from pathlib import Path

RATE = 24000
CHUNK = RATE // 10 * 2  # 100 ms of PCM16 mono


class HelperAudio:
    def __init__(self, helper: Path, *, voice_processing: bool = True, log=print):
        self.helper, self.vp, self.log = helper, voice_processing, log
        self.proc: asyncio.subprocess.Process | None = None
        self.drained = asyncio.Event()
        self.drained.set()
        self.ready = asyncio.Event()
        self.vp_active = False
        self._events_task: asyncio.Task | None = None

    @property
    def speaking(self) -> bool:
        return not self.drained.is_set()

    async def start(self) -> None:
        args = [str(self.helper)] + ([] if self.vp else ["--no-vp"])
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        self._events_task = asyncio.create_task(self._events())
        try:
            await asyncio.wait_for(self.ready.wait(), timeout=5)
        except asyncio.TimeoutError:
            raise RuntimeError("nox-audio helper did not start")

    async def _events(self) -> None:
        assert self.proc and self.proc.stderr
        async for raw in self.proc.stderr:
            try:
                ev = json.loads(raw)
            except ValueError:
                self.log(f"nox-audio: {raw.decode(errors='replace').strip()}")
                continue
            kind = ev.get("ev")
            if kind == "ready":
                self.vp_active = bool(ev.get("vp"))
                self.log(f"nox-audio ready {ev}")
                self.ready.set()
            elif kind == "drained":
                self.drained.set()
            elif kind == "error":
                self.log(f"nox-audio error: {ev.get('msg')}")
                if "voice processing" in str(ev.get("msg")):
                    self.vp = False

    async def frames(self):
        checked = 0
        while True:
            assert self.proc and self.proc.stdout
            try:
                chunk = await self.proc.stdout.readexactly(CHUNK)
            except asyncio.IncompleteReadError:
                return
            if self.vp_active and checked < 12:
                # A live mic never reads exact digital zeros for 1.2 s. If echo-cancelled
                # capture does (wrong channel / blocked), fall back to plain capture.
                checked = 99 if any(chunk) else checked + 1
                if checked == 12:
                    self.log("nox-audio: echo-cancelled mic is silent; restarting without voice processing")
                    await self.close()
                    self.vp, self.ready = False, asyncio.Event()
                    await self.start()
                    continue
            yield chunk

    async def discard_backlog(self) -> None:
        """Drop mic frames already buffered (they predate now); stop at the first real-time wait."""
        assert self.proc and self.proc.stdout
        while True:
            try:
                await asyncio.wait_for(self.proc.stdout.readexactly(CHUNK), 0.02)
            except (asyncio.TimeoutError, asyncio.IncompleteReadError):
                return

    def _send(self, kind: bytes, payload: bytes = b"") -> None:
        if self.proc and self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.write(kind + struct.pack("<I", len(payload)) + payload)

    def play(self, pcm: bytes) -> None:
        if pcm:
            self.drained.clear()
            self._send(b"A", pcm)

    def flush(self) -> None:
        self._send(b"F")

    async def close(self) -> None:
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()
            try:
                await asyncio.wait_for(self.proc.wait(), 2)
            except asyncio.TimeoutError:
                self.proc.kill()
        if self._events_task:
            self._events_task.cancel()


def tts_pcm(text: str, voice: str = "Samantha") -> bytes:
    """macOS `say` to raw 24 kHz PCM16, no sound played."""
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / "u.wav"
        subprocess.run(["say", "-v", voice, "-o", str(out), "--data-format=LEI16@24000", text], check=True)
        with wave.open(str(out)) as w:
            return w.readframes(w.getnframes())


class SimulatedAudio:
    """Silent test rig: utterances are injected as mic audio, speech goes to a wav."""

    vp_active = True

    def __init__(self, utterances: list[str], out_wav: Path, *, gap_s: float = 1.0, log=print, live=None):
        self.live = live
        self.pending = [tts_pcm(u) for u in utterances]
        self.texts = list(utterances)
        self.out = wave.open(str(out_wav), "wb")
        self.out.setnchannels(1); self.out.setsampwidth(2); self.out.setframerate(RATE)
        self.gap_s, self.log = gap_s, log
        self.drained = asyncio.Event(); self.drained.set()
        self._play_until = 0.0
        self._next_at = time.time() + 0.8
        self.injected_at: list[float] = []
        self._watch: asyncio.Task | None = None

    @property
    def speaking(self) -> bool:
        return not self.drained.is_set()

    async def start(self) -> None:
        self._watch = asyncio.create_task(self._drain_watch())

    async def _drain_watch(self) -> None:
        while True:
            await asyncio.sleep(0.05)
            if not self.drained.is_set() and time.time() >= self._play_until:
                self.drained.set()
                self._next_at = time.time() + self.gap_s

    async def discard_backlog(self) -> None:
        return

    async def frames(self):
        silence = b"\x00" * CHUNK
        buf = b""
        while True:
            if self.live is not None:  # tests: the rest of the wake detector's mic stream
                while not self.live.empty():
                    buf += self.live.get()
                if len(buf) >= CHUNK:
                    yield buf[:CHUNK]; buf = buf[CHUNK:]
                    await asyncio.sleep(0.05)
                    continue
            if self.pending and not self.speaking and time.time() >= self._next_at:
                pcm = self.pending.pop(0)
                self.log(f"sim: user says {self.texts.pop(0)!r}")
                for i in range(0, len(pcm), CHUNK):
                    yield pcm[i:i + CHUNK].ljust(CHUNK, b"\x00")
                    await asyncio.sleep(0.1)
                self.injected_at.append(time.time())
                self._next_at = float("inf")  # wait for Nox to answer first
            else:
                yield silence
                await asyncio.sleep(0.1)

    def play(self, pcm: bytes) -> None:
        if pcm:
            self.out.writeframes(pcm)
            self.drained.clear()
            self._play_until = max(self._play_until, time.time()) + len(pcm) / (RATE * 2)

    def flush(self) -> None:
        self._play_until = time.time()

    async def close(self) -> None:
        if self._watch:
            self._watch.cancel()
        self.out.close()
