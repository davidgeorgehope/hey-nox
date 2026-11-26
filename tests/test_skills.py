import os, stat, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.skills import Library


def write(d: Path, name: str, body: str) -> None:
    p = d / name
    p.write_text(body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR)


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        write(d, "pool.sh", "#!/bin/sh\n# nox-skill: pool_status\n# description: Say whether the pool pump is on or off.\n# side-effects: no\necho Pool pump is off.\n")
        write(d, "run.sh", "#!/bin/sh\n# nox-skill: pool_run\n# description: Run the pool pump for a number of hours.\n# args: hours:int Hours to run\necho \"Running for $NOX_ARG_HOURS hours.\"\necho 'NOX_AFTER_SPEECH: true'\n")
        write(d, "tv.sh", "#!/bin/sh\n# nox-skill: tv_pause\n# description: Pause the living room TV.\necho Paused.\n")
        write(d, "nohdr.sh", "#!/bin/sh\necho hi\n")
        self.lib = Library([d])

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_headed_executables_load(self):
        self.assertEqual(set(self.lib.skills), {"pool_status", "pool_run", "tv_pause"})

    def test_catalog_shows_args(self):
        self.assertIn("pool_run(hours:integer)", self.lib.catalog())

    def test_confident_match_runs_only_argless_clear_winner(self):
        self.assertEqual(self.lib.confident_match("is the pool pump on").name, "pool_status")
        self.assertIsNone(self.lib.confident_match("tell me a joke"))

    def test_run_passes_args_and_after_speech(self):
        r = self.lib.run("pool_run", {"hours": 3})
        self.assertTrue(r.ok)
        self.assertEqual(r.text, "Running for 3 hours.")
        self.assertEqual(r.after_speech, ["true"])

    def test_missing_arg_is_reported_not_run(self):
        r = self.lib.run("pool_run", {})
        self.assertFalse(r.ok)
        self.assertIn("hours", r.text)


if __name__ == "__main__":
    unittest.main()
