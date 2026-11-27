import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.wakeword import heard_request, is_wake, spotted


class WakeWordTest(unittest.TestCase):
    def test_hits(self):
        for t in [
            "hey knox", "they knocks", "okay knocks play some music", "hey knocks what's the weather",
            "the knocks one", "knox what time is it", "so anyway hey nox turn it off", "hi nocks", "nox",
            # Today's miss: Vosk heard "hey nox, play some country and western" as this:
            "hey dogs play some cut your was done on you tube",
            "hey dogs play some country and western",
            "hey dogs, play some country music",
            "hey docks play some jazz",
            "hey fox what's the weather",
            "hey socks can you play some music",
        ]:
            self.assertTrue(is_wake(t), t)

    def test_misses(self):
        for t in [
            "", "what a lovely day for a walk", "knox's afford in kentucky", "there was a knock at the door",
            "hey dog what's up", "fort knox is in kentucky", "the dog knocked it over",
            # Near-miss name without a request (talking to the pets, or a stray "hey dogs"):
            "hey dogs", "hey dogs come here", "hey docks", "hey fox in the henhouse",
        ]:
            self.assertFalse(is_wake(t), t)


class SpotterTextTest(unittest.TestCase):
    def test_only_the_whole_phrase_counts(self):
        self.assertTrue(spotted("hey knox [unk] | [unk]"))
        self.assertTrue(spotted("[unk] hey knocks"))
        self.assertFalse(spotted("[unk] knox [unk]"))  # "knock knock" comes out like this
        self.assertFalse(spotted("hey [unk]"))


class StrongTranscriptTest(unittest.TestCase):
    """What the clip's speech to text returns decides whether Nox answers, and what it's asked."""

    def test_requests(self):
        cases = {
            "Hey Nox, play some country and western.": "play some country and western",
            "Hey Knox, what's the weather?": "what's the weather",
            "Hey, Nox. Stop the music.": "stop the music",
            "Nox, what time is it?": "what time is it",
            "So anyway, hey Nox, turn it off.": "turn it off",
            "Hey Nox.": "",
            "Hey, Nox!": "",
            "Yeah Knox, play some country and western.": "play some country and western",
        }
        for text, want in cases.items():
            self.assertEqual(heard_request(text), want, text)

    def test_not_addressed(self):
        for text in ["Hey, not now please.", "We went to Fort Knox.", "Knock knock, who's there?", "", "Hey Nick."]:
            self.assertIsNone(heard_request(text), text)


if __name__ == "__main__":
    unittest.main()
