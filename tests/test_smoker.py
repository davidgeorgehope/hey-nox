import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills"))
from smoker import decode_cook, speak_status, speak_lock_result, LOCKED, UNLOCKED


OFF = "0001012C0168000500023F00EF0100000000"
PREHEAT = "0201012C00F0000502093F00EF0100000000"


class SmokerSpeechTest(unittest.TestCase):
    def test_decode_off_and_preheat(self):
        off = decode_cook(OFF)
        self.assertEqual(off["state"], "off")
        self.assertEqual(off["mode"], "custom")
        self.assertEqual(off["target_f"], 300)
        self.assertEqual(off["minutes"], 360)
        self.assertFalse(off["busy"])
        pre = decode_cook(PREHEAT)
        self.assertEqual(pre["state"], "cooking")
        self.assertEqual(pre["sub"], "preheating")
        self.assertEqual(pre["minutes"], 240)
        self.assertTrue(pre["busy"])

    def test_status_mentions_lock_and_phase(self):
        text = speak_status(decode_cook(PREHEAT), UNLOCKED)
        self.assertIn("preheating", text)
        self.assertIn("300", text)
        self.assertIn("unlocked", text)
        self.assertIn("4 hours", text)
        off = speak_status(decode_cook(OFF), LOCKED)
        self.assertIn("off", off)
        self.assertIn("locked", off)

    def test_rejected_lock_while_cooking_is_explicit(self):
        text, code = speak_lock_result(want=LOCKED, got=UNLOCKED, cook=decode_cook(PREHEAT), posted=True)
        self.assertEqual(code, 1)
        self.assertIn("didn't accept", text)
        self.assertIn("preheating", text)

    def test_rejected_lock_while_idle_does_not_blame_cooking(self):
        text, code = speak_lock_result(want=LOCKED, got=UNLOCKED, cook=decode_cook(OFF), posted=True)
        self.assertEqual(code, 1)
        self.assertIn("didn't accept", text)
        self.assertIn("off", text)
        self.assertNotIn("cook is running", text)

    def test_already_locked(self):
        text, code = speak_lock_result(want=LOCKED, got=LOCKED, cook=decode_cook(OFF), posted=False)
        self.assertEqual(code, 0)
        self.assertIn("already locked", text)


if __name__ == "__main__":
    unittest.main()
