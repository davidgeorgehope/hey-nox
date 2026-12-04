import json, os, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from heynox import outcomes


class MicPolicySwiftTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("swiftc"), "swiftc not available")
    def test_policy(self):
        with tempfile.TemporaryDirectory() as d:
            exe = Path(d) / "t"
            # the test file needs top-level code, so it is the only file named main.swift
            main = Path(d) / "main.swift"
            main.write_text((ROOT / "tests/swift/micpolicy_tests.swift").read_text())
            b = subprocess.run(["swiftc", str(ROOT / "audio/MicPolicy.swift"), str(main), "-o", str(exe)],
                               capture_output=True, text=True)
            self.assertEqual(b.returncode, 0, b.stderr)
            r = subprocess.run([str(exe)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class MicOutageReportTest(unittest.TestCase):
    def test_voice_error_without_request_counts_as_failure(self):
        recs = [{"ts": "2026-12-03T22:00:00-05:00", "kind": "voice_error", "request": None,
                 "reason": "no usable microphone", "error": "nox-ear: no usable microphone: only virtual"},
                {"ts": "2026-12-03T22:01:00-05:00", "kind": "request", "outcome": "ok"}]
        f = outcomes.failures(recs)
        self.assertEqual(len(f), 1)
        self.assertIn("no usable microphone", outcomes.describe(f[0]))

    def test_report_cli_counts_outage(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "o.jsonl"
            outcomes.append({"kind": "voice_error", "request": None, "reason": "input format mismatch",
                             "error": "nox-ear: input format mismatch: x"}, p)
            out = subprocess.run([sys.executable, "-m", "heynox.outcomes", "report", "--since", "24h"], cwd=ROOT,
                                 env={**os.environ, "HEYNOX_OUTCOMES": str(p)}, capture_output=True, text=True).stdout
            self.assertIn("1 failure line(s)", out)
            self.assertIn("input format mismatch", out)


if __name__ == "__main__":
    unittest.main()
