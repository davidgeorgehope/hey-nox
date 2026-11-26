import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.wakeword import is_wake


class WakeWordTest(unittest.TestCase):
    def test_hits(self):
        for t in ["hey knox", "they knocks", "okay knocks play some music", "hey knocks what's the weather",
                  "the knocks one", "knox what time is it", "so anyway hey nox turn it off", "hi nocks", "nox"]:
            self.assertTrue(is_wake(t), t)

    def test_misses(self):
        for t in ["", "what a lovely day for a walk", "knox's afford in kentucky", "there was a knock at the door",
                  "hey dog what's up", "fort knox is in kentucky", "the dog knocked it over"]:
            self.assertFalse(is_wake(t), t)


if __name__ == "__main__":
    unittest.main()
