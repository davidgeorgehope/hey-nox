"""The wake clip's decision: answer, ignore, or hand the audio over."""
import concurrent.futures, sys, threading, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from heynox.stt import Transcript
    from heynox.wake import Clip
except ImportError as exc:  # vosk isn't installed off the Mac
    raise unittest.SkipTest(f"heynox.wake needs vosk: {exc}")

QUIET, LOUD = b"\x00\x00" * 2400, b"\x10\x27" * 2400  # 100 ms chunks: silence, and a constant 10000


class FakeStream:
    def __init__(self):
        self.fed, self.closed, self.text, self.error, self.turn_ended, self.end_s = [], False, "", None, False, None
        self.done = threading.Event()

    def feed(self, chunk): self.fed.append(chunk)
    def close(self): self.closed = True

    def turn(self, text, end_s=1.2):
        self.text, self.turn_ended, self.end_s = f"{self.text} {text}".strip(), True, end_s

    def finish(self, error=None):
        self.error = error
        self.done.set()


class Inline(concurrent.futures.Executor):
    def submit(self, fn, *args):
        f = concurrent.futures.Future()
        try:
            f.set_result(fn(*args))
        except Exception as exc:
            f.set_exception(exc)
        return f


def clip(stream, transcribe=lambda pcm: Transcript("", 1.4), max_s=10.0):
    c = Clip([QUIET] * 5 + [LOUD] * 5, t_first=100.0, stream=stream, transcribe=transcribe, pool=Inline(), max_s=max_s)
    return c


def fail(pcm):
    raise OSError("network down")


class ClipTest(unittest.TestCase):
    def test_a_stray_turn_in_the_preroll_does_not_end_the_clip(self):
        s = FakeStream(); c = clip(s, transcribe=fail)
        s.turn("Yeah.")
        self.assertIsNone(c.poll(101.0, False))
        self.assertIsNone(c.verify)
        s.turn("Hey Nox, stop the music.")
        self.assertEqual(c.poll(101.5, False).text, "Yeah. Hey Nox, stop the music.")

    def test_streamed_wake_answers_without_a_second_pass(self):
        s = FakeStream(); c = clip(s, transcribe=fail)
        c.add(LOUD)
        self.assertIsNone(c.poll(101.1, False))
        self.assertEqual(s.fed, [LOUD])
        s.turn("Hey Nox, play some country and western.")
        out = c.poll(101.2, False)
        self.assertEqual((out.kind, out.text, out.via, out.end_s), ("answer", "Hey Nox, play some country and western.", "stream", 1.2))

    def test_a_misheard_name_is_rescued_by_the_whole_clip(self):
        s = FakeStream(); seen = []
        c = clip(s, transcribe=lambda pcm: seen.append(pcm) or Transcript("Hey Nox, play some country and western.", 1.4))
        s.turn("Hang up. Play some country and western.")
        self.assertIsNone(c.poll(101.0, True))  # both heard the end: second opinion straight away
        out = c.poll(101.1, False)
        self.assertEqual((out.kind, out.via, out.end_s), ("answer", "clip", 1.4))
        self.assertTrue(s.closed)
        self.assertEqual(len(seen[0]), 10 * len(QUIET))  # pre-roll included

    def test_not_addressed_twice_is_ignored(self):
        s = FakeStream(); c = clip(s, transcribe=lambda pcm: Transcript("Hey, not now please.", 1.4))
        s.turn("Hey, not now please.")
        c.poll(101.0, True)
        self.assertEqual(c.poll(101.1, False).kind, "ignore")

    def test_vosk_waits_a_moment_for_a_stream_mid_turn(self):
        s = FakeStream(); c = clip(s, transcribe=lambda pcm: Transcript("Hey Nox, what's the weather?", 1.4))
        self.assertIsNone(c.poll(101.0, True))
        self.assertIsNone(c.poll(101.3, False))
        self.assertIsNone(c.verify)
        c.poll(101.5, False)
        self.assertEqual(c.poll(101.6, False).via, "clip")

    def test_dead_stream_waits_for_vosk_then_verifies(self):
        s = FakeStream(); c = clip(s, transcribe=lambda pcm: Transcript("Hey Nox, stop the music.", 1.4))
        s.finish(OSError("connect failed"))
        self.assertIsNone(c.poll(101.0, False))  # still talking, as far as Vosk knows
        self.assertIsNone(c.verify)
        c.poll(101.5, True)
        self.assertEqual(c.poll(101.6, False).kind, "answer")

    def test_no_speech_to_text_at_all_hands_the_audio_over(self):
        s = FakeStream(); c = clip(s, transcribe=fail)
        s.finish(OSError("connect failed"))
        c.poll(101.5, True)
        self.assertEqual(c.poll(101.6, False).kind, "handoff")

    def test_endless_audio_is_capped_and_verified(self):
        s = FakeStream(); c = clip(s, transcribe=lambda pcm: Transcript("Hey Nox.", 1.4), max_s=3)
        self.assertIsNone(c.poll(102.0, False))
        c.poll(104.1, False)  # 3 s of live audio after the 1 s pre-roll
        self.assertTrue(s.closed)
        self.assertEqual(c.poll(104.2, False).kind, "answer")


if __name__ == "__main__":
    unittest.main()
