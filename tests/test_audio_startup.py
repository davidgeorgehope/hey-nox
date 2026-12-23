import asyncio
import io
import json
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox import audio

# Allow importing voice in minimal test environments where websockets isn't installed.
if "websockets" not in sys.modules:
    sys.modules["websockets"] = types.SimpleNamespace(connect=None)
from heynox import voice


def make_helper(tmp: Path, script: str) -> Path:
    p = tmp / "fake-nox-audio"
    p.write_text("#!/usr/bin/env python3\n" + script)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


class HelperAudioStartupTest(unittest.TestCase):
    def test_slow_ready_succeeds_within_configured_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            helper = make_helper(Path(td), """
import json, sys, time
time.sleep(0.25)
sys.stderr.write(json.dumps({"ev": "ready", "vp": False, "in_rate": 48000, "in_ch": 2}) + "\\n")
sys.stderr.flush()
time.sleep(5)
""")
            async def go():
                h = audio.HelperAudio(helper, voice_processing=False, log=lambda *_: None, start_timeout=2.0)
                await h.start()
                try:
                    self.assertTrue(h.ready.is_set())
                    self.assertFalse(h.vp_active)
                finally:
                    await h.close()
            asyncio.run(go())

    def test_early_exit_fails_fast_with_error_message(self):
        with tempfile.TemporaryDirectory() as td:
            helper = make_helper(Path(td), """
import json, sys
sys.stderr.write(json.dumps({"ev": "error", "msg": "no input device"}) + "\\n")
sys.stderr.flush()
sys.exit(3)
""")
            async def go():
                h = audio.HelperAudio(helper, voice_processing=False, log=lambda *_: None, start_timeout=10.0)
                t0 = time.monotonic()
                with self.assertRaises(RuntimeError) as ctx:
                    await h.start()
                elapsed = time.monotonic() - t0
                self.assertLess(elapsed, 2.0)
                self.assertIn("exited (3)", str(ctx.exception))
                self.assertIn("no input device", str(ctx.exception))
            asyncio.run(go())

    def test_timeout_terminates_helper_process(self):
        with tempfile.TemporaryDirectory() as td:
            helper = make_helper(Path(td), """
import time
time.sleep(30)
""")
            async def go():
                h = audio.HelperAudio(helper, voice_processing=False, log=lambda *_: None, start_timeout=0.2)
                with self.assertRaises(RuntimeError) as ctx:
                    await h.start()
                self.assertIn("did not start within", str(ctx.exception))
                self.assertIsNotNone(h.proc.returncode)
            asyncio.run(go())

    def test_cancel_terminates_helper_process(self):
        with tempfile.TemporaryDirectory() as td:
            helper = make_helper(Path(td), """
import time
time.sleep(30)
""")
            async def go():
                h = audio.HelperAudio(helper, voice_processing=False, log=lambda *_: None, start_timeout=10.0)
                task = asyncio.create_task(h.start())
                await asyncio.sleep(0.15)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertIsNotNone(h.proc.returncode)
            asyncio.run(go())

    def test_env_overrides_default_timeout(self):
        old = os.environ.get("HEYNOX_AUDIO_START_TIMEOUT_S")
        os.environ["HEYNOX_AUDIO_START_TIMEOUT_S"] = "22.5"
        try:
            h = audio.HelperAudio(Path("/bin/true"), log=lambda *_: None)
            self.assertEqual(h.start_timeout, 22.5)
        finally:
            if old is None:
                os.environ.pop("HEYNOX_AUDIO_START_TIMEOUT_S", None)
            else:
                os.environ["HEYNOX_AUDIO_START_TIMEOUT_S"] = old


class _DummyWs:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


class _AwaitableConnect:
    """Mimics websockets.connect(), which is an awaitable rather than a coroutine."""
    def __init__(self, ws, delay=0.0):
        self.ws = ws
        self.delay = delay

    def __await__(self):
        async def _inner():
            if self.delay:
                await asyncio.sleep(self.delay)
            return self.ws
        return _inner().__await__()


class _FakeAudio:
    def __init__(self, delay=0.0, fail=None):
        self.delay = delay
        self.fail = fail
        self.closed = False
        self.cancelled = False

    async def start(self):
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.fail:
                raise self.fail
        except asyncio.CancelledError:
            self.cancelled = True
            raise

    async def close(self):
        self.closed = True


class _DelayedStream:
    def __init__(self, line: str, delay: float):
        self.line = line
        self.delay = delay

    def readline(self) -> str:
        if self.delay:
            time.sleep(self.delay)
        return self.line


class PrewarmCancelTest(unittest.TestCase):
    def test_eof_during_slow_audio_cancels_cleanly_without_error(self):
        async def go():
            ws = _DummyWs()
            aud = _FakeAudio(delay=5.0)
            stream = _DelayedStream("", delay=0.05)
            t0 = time.monotonic()
            got_ws, fut = await voice._startup_with_heard(_AwaitableConnect(ws, delay=0.01), aud, stream=stream)
            elapsed = time.monotonic() - t0
            self.assertIsNone(got_ws)
            self.assertTrue(fut.done())
            self.assertIsNone(fut.result())
            self.assertTrue(aud.cancelled)
            self.assertTrue(aud.closed)
            self.assertTrue(ws.closed)
            self.assertLess(elapsed, 1.0)
        asyncio.run(go())

    def test_real_transcript_completes_startup_and_returns_future(self):
        async def go():
            ws = _DummyWs()
            aud = _FakeAudio(delay=0.05)
            payload = json.dumps({"text": "hey nox, play jazz", "speech_end": 123.4}) + "\n"
            stream = _DelayedStream(payload, delay=0.01)
            got_ws, fut = await voice._startup_with_heard(_AwaitableConnect(ws, delay=0.02), aud, stream=stream)
            self.assertIs(got_ws, ws)
            self.assertFalse(ws.closed)
            self.assertFalse(aud.closed)
            self.assertEqual((await fut)["text"], "hey nox, play jazz")
        asyncio.run(go())

    def test_real_audio_failure_still_raises_when_not_cancelled(self):
        async def go():
            ws = _DummyWs()
            aud = _FakeAudio(delay=0.05, fail=RuntimeError("nox-audio helper exited (3)"))
            stream = _DelayedStream("", delay=2.0)
            with self.assertRaises(RuntimeError):
                await voice._startup_with_heard(_AwaitableConnect(ws, delay=0.01), aud, stream=stream)
            self.assertTrue(ws.closed)
            self.assertTrue(aud.closed)
        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
