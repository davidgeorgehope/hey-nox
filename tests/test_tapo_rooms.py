import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.tapo_room import bare_near_miss, pick_winner, speech_level
from heynox.wakeword import ONLY_CALLED, addressed


class BareNearMissTest(unittest.TestCase):
    def test_kitchen_bare_wake_heard_as_hey_no(self):
        # 2026-12-24 18:44:42 kitchen: spotter 'hey knox', clip transcript 'Hey, no.' -> was ignored
        self.assertTrue(bare_near_miss("Hey, no.", True))
        self.assertEqual(addressed("Hey Nox."), ONLY_CALLED)

    def test_other_bare_spellings(self):
        for t in ["Hey no", "No.", "Hey, now.", "hey know", "Hey nope"]:
            self.assertTrue(bare_near_miss(t, True), t)

    def test_needs_the_spotter(self):
        self.assertFalse(bare_near_miss("Hey, no.", False))

    def test_not_for_other_speech(self):
        for t in ["", "Hey, not now please.", "Hey, no thanks", "No way", "What's the time?", "Hey, Noah"]:
            self.assertFalse(bare_near_miss(t, True), t)


class ArbitrationTest(unittest.TestCase):
    def test_loudest_room_wins(self):
        cands = [
            {"camera": "landing", "level": 420.0, "candidate_at": 100.0},
            {"camera": "kitchen", "level": 1850.0, "candidate_at": 100.2},
            {"camera": "bedroom3", "level": 900.0, "candidate_at": 100.1},
        ]
        self.assertEqual(pick_winner(cands)["camera"], "kitchen")

    def test_tie_goes_to_the_room_that_heard_it_first(self):
        cands = [
            {"camera": "pool", "level": 500.0, "candidate_at": 50.3},
            {"camera": "kitchen", "level": 500.0, "candidate_at": 50.0},
        ]
        self.assertEqual(pick_winner(cands)["camera"], "kitchen")

    def test_single_room(self):
        self.assertEqual(pick_winner([{"camera": "kitchen", "level": 1.0, "candidate_at": 0.0}])["camera"], "kitchen")

    def test_speech_level_uses_loudest_part(self):
        quiet = (b"\x10\x00") * 2400
        loud = (b"\x00\x20") * 2400
        self.assertGreater(speech_level([quiet, loud, quiet]), speech_level([quiet, quiet, quiet]))
        self.assertEqual(speech_level([]), 0.0)


if __name__ == "__main__":
    unittest.main()
