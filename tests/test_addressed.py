"""Only speech from "hey Nox" on reaches the assistant."""
import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.wakeword import addressed


class AddressedTest(unittest.TestCase):
    def test_chatter_before_the_wake_phrase_is_dropped(self):
        self.assertEqual(addressed("Time to change into your jammies and wash your teeth. Hey Knox, what time is it?"),
                         "hey knox what time is it")
        self.assertEqual(addressed("So anyway, hey Nox, turn it off."), "hey nox turn it off")

    def test_only_the_name_is_just_a_call(self):
        for t in ["Hey Knox", "Hey, Nox!", "Time to change into your jammies. Hey, Nox."]:
            self.assertEqual(addressed(t), "Hey Nox.", t)

    def test_trailing_chatter_that_repeats_the_earlier_chatter_is_not_a_request(self):
        self.assertEqual(addressed("Time to change into your jammies and wash your teeth. Hey, Nox. "
                                   "Time to change into your jammies and"), "Hey Nox.")
        self.assertEqual(addressed("Time to change into your jammies and wash your teeth. Hey Nox, "
                                   "time to change into your jammies and wash your teeth."), "Hey Nox.")

    def test_a_real_request_after_chatter_is_kept(self):
        self.assertEqual(addressed("What's the weather like? Hey Nox, play some country and western."),
                         "hey nox play some country and western")
        self.assertEqual(addressed("Stop it. Hey Nox, stop the music."), "hey nox stop the music")

    def test_not_addressed_is_unchanged(self):
        self.assertEqual(addressed("Hey, not now please."), "Hey, not now please.")


if __name__ == "__main__":
    unittest.main()
