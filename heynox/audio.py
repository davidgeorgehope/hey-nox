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
import os
import struct
import subprocess
import tempfile
import time
import wave
from pathlib import Path

RATE = 24000
CHUNK = RATE // 10 * 2  # 100 ms of PCM16 mono


DEFAULT_START_TIMEOUT_S = 15.0


class HelperAudio:
    def __init__(self, helper: Path, *, voice_processing: bool = True, log=print,
                 start_timeout: float | None = None):
        self.helper, self.vp, self.log = helper, voice_processing, log
        if start_timeout is None:
            try:
                start_timeout = float(os.environ.get("HEYNOX_AUDIO_START_TIMEOUT_S", DEFAULT_START_TIMEOUT_S))
            except ValueError:
                start_timeout = DEFAULT_START_TIMEOUT_S
        self.start_timeout = start_timeout
        self.proc: asyncio.subprocess.Process | None = None
        self.drained = asyncio.Event()
        self.drained.set()
        self.ready = asyncio.Event()
        self.vp_active = False
        self._last_error: str | None = None
        self._events_task: asyncio.Task | None = None

    @property
    def speaking(self) -> bool:
        return not self.drained.is_set()

    async def start(self) -> None:
        args = [str(self.helper)] + ([] if self.vp else ["--no-vp"])
        self._last_error = None
        self.proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        self._events_task = asyncio.create_task(self._events())
        ready_task = asyncio.create_task(self.ready.wait())
        exit_task = asyncio.create_task(self.proc.wait())
        try:
            done, pending = await asyncio.wait(
                {ready_task, exit_task}, timeout=self.start_timeout,
                return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            if ready_task in done:
                return
            if exit_task in done:
                # Let _events drain any final error line emitted just before exit.
                try:
                    await asyncio.wait_for(asyncio.shield(self._events_task), timeout=0.2)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                rc = exit_task.result()
                detail = f": {self._last_error}" if self._last_error else ""
                await self.close()
                raise RuntimeError(f"nox-audio helper exited ({rc}) before ready{detail}")
            detail = f": {self._last_error}" if self._last_error else ""
            await self.close()
            raise RuntimeError(f"nox-audio helper did not start within {self.start_timeout:g}s{detail}")
        except asyncio.CancelledError:
            ready_task.cancel()
            exit_task.cancel()
            await self.close()
            raise

    async def _events(self) -> None:
        assert self.proc and self.proc.stderr
        async for raw in self.proc.stderr:
            try:
                ev = json.loads(raw)
            except ValueError:
                text = raw.decode(errors="replace").strip()
                if text:
                    self._last_error = text
                self.log(f"nox-audio: {text}")
                continue
            kind = ev.get("ev")
            if kind == "ready":
                self.vp_active = bool(ev.get("vp"))
                self.log(f"nox-audio ready {ev}")
                self.ready.set()
            elif kind == "drained":
                self.drained.set()
            elif kind == "error":
                msg = ev.get("msg")
                if msg:
                    self._last_error = str(msg)
                self.log(f"nox-audio error: {msg}")
                if "voice processing" in str(msg):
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
