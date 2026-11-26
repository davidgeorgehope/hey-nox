import asyncio, json, os, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox import fallback, voice
from heynox.skills import Library


class QueueTest(unittest.TestCase):
    def test_slow_path_returns_immediately_with_the_heads_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            spawned = []
            real = fallback.subprocess.Popen
            fallback.subprocess.Popen = lambda *a, **k: spawned.append(a)  # don't start a real worker
            try:
                res = asyncio.run(fallback.ask_grok("tidy my downloads", Library([tmp]), skills_dir=tmp, cwd=tmp, jobs=tmp / "jobs"))
            finally:
                fallback.subprocess.Popen = real
            self.assertTrue(res.queued)
            self.assertIn("a little longer", res.text)
            self.assertEqual(len(spawned), 1)
            (job,) = (tmp / "jobs").iterdir()
            self.assertEqual(json.loads((job / "task.json").read_text())["task"], "tidy my downloads")

    def test_announcement_lists_every_finished_job(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for i, ok in enumerate((True, False)):
                f = Path(tmp) / f"{i}.json"
                f.write_text(json.dumps({"request": f"task {i}", "ok": ok, "text": f"result {i}", "duration_s": 3}))
                files.append(f)
            text = voice.announcement(files)
            self.assertIn("task 0", text); self.assertIn("result 1", text); self.assertIn("failed", text)


if __name__ == "__main__":
    unittest.main()
