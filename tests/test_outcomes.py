import json, os, stat, sys, tempfile, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox import outcomes
from heynox.skills import Library


def kinds(path):
    return [r["kind"] for r in outcomes.read(path)]


class RecorderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "outcomes.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def rec(self, mode="wake"):
        return outcomes.Recorder(mode, path=self.path, spawn_checks=False)

    def test_good_request(self):
        r = self.rec()
        r.wake("Hey Nox, play some drum and bass", vosk="hey knocks play some drum and bass")
        r.reply("On it.")
        r.tool("run_skill", {"name": "music_play"}, ok=True, text="Playing UKF Liquid Drum and Bass.",
               duration_s=2.1, skill="music_play", skill_args={"query": "drum and bass"}, verify_after=60)
        req = r.finish("end_conversation")
        self.assertEqual(req["outcome"], "ok")
        self.assertTrue(req["wake_verified"])
        self.assertEqual(req["vosk"], "hey knocks play some drum and bass")
        tool = outcomes.read(self.path)[0]
        self.assertEqual(tool["verify_after_s"], 60)
        self.assertEqual(tool["check"], {"ok": True, "reason": "exit 0 with a result"})

    def test_failed_tool_and_empty_result_fail_the_request(self):
        r = self.rec()
        r.wake("hey nox lock the smoker")
        r.tool("run_skill", {}, ok=False, text="smoker_lock failed", duration_s=1, skill="smoker_lock")
        r.tool("run_skill", {}, ok=True, text="", duration_s=1, skill="smoker_status")
        req = r.finish("no follow-up")
        self.assertEqual(req["outcome"], "fail")
        self.assertEqual(req["reasons"], ["smoker_lock: the tool reported failure", "smoker_status: empty result"])

    def test_verified_wake_with_no_tool_and_no_answer_is_a_silence_failure(self):
        r = self.rec()
        r.wake("hey nox what's the weather")
        req = r.finish("no follow-up")
        self.assertEqual(req["outcome"], "fail")
        self.assertIn("silence", req["reasons"][0])

    def test_voice_error_is_logged_and_fails(self):
        r = self.rec()
        r.wake("hey nox hi")
        r.error({"message": "rate limited"})
        r.reply("Hi.")
        self.assertEqual(r.finish("no follow-up")["outcome"], "fail")
        self.assertEqual(kinds(self.path), ["voice_error", "request"])

    def test_chatter_that_was_not_for_nox_is_not_written(self):
        r = self.rec()
        self.assertIsNone(r.finish("not addressed"))
        self.assertFalse(self.path.exists())

    def test_repeat_within_30s_flags_the_previous_request(self):
        r = self.rec()
        r.wake("Hey Nox, play some drum and bass")
        r.reply("On it.")
        first = r.finish("no follow-up")
        r2 = self.rec()
        r2.wake("hey nox play drum and bass please")
        rep = [x for x in outcomes.read(self.path) if x["kind"] == "repeat"]
        self.assertEqual(len(rep), 1)
        self.assertEqual(rep[0]["of"], first["request"])
        self.assertEqual(rep[0]["reason"], "asked again")

    def test_correction_counts_and_unrelated_does_not(self):
        r = self.rec(); r.wake("hey nox play some jazz"); r.reply("On it."); r.finish("no follow-up")
        self.rec().wake("hey nox what's the time")
        self.assertNotIn("repeat", kinds(self.path))
        self.rec().wake("Hey Nox, no, I said drum and bass")
        self.assertIn("repeat", kinds(self.path))

    def test_handoff_takes_the_first_thing_heard_as_the_request(self):
        r = self.rec("handoff")
        r.heard_text("play some country and western")
        r.heard_text("thanks")
        r.reply("On it.")
        req = r.finish("end_conversation")
        self.assertEqual(req["transcript"], "play some country and western")
        self.assertEqual(req["heard"], ["thanks"])
        self.assertFalse(req["wake_verified"])


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.path = d / "outcomes.jsonl"
        p = d / "flaky.sh"
        p.write_text("#!/bin/sh\n# nox-skill: flaky\n# description: flaky\n# verify-after: 5\n"
                     'if [ "$NOX_VERIFY" = 1 ]; then [ "$NOX_ARG_Q" = good ] && echo "ok: still on" && exit 0; '
                     'echo "fail: it stopped ($NOX_RESULT)"; exit 1; fi\necho started\n')
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
        self.dir = d

    def tearDown(self):
        self.tmp.cleanup()

    def job(self, q, tool_ts):
        return {"request": "r1", "tool_ts": tool_ts, "skill": "flaky", "args": {"q": q}, "result": "started",
                "after_s": 5, "dirs": [str(self.dir)], "path": str(self.path)}

    def test_verify_hook_ok_and_fail(self):
        ts = outcomes.now_iso()
        ok = outcomes.run_check(self.job("good", ts), sleep=lambda s: None)
        self.assertEqual((ok["ok"], ok["reason"]), (True, "still on"))
        bad = outcomes.run_check(self.job("bad", ts), sleep=lambda s: None)
        self.assertEqual((bad["ok"], bad["reason"]), (False, "it stopped (started)"))
        self.assertEqual(len(outcomes.failures(outcomes.read(self.path))), 1)

    def test_a_later_tool_call_supersedes_the_check(self):
        outcomes.append({"kind": "tool", "request": "r2", "tool": "run_skill", "skill": "music_pause",
                         "check": {"ok": True}}, self.path)
        res = outcomes.run_check(self.job("bad", "2000-01-01T00:00:00-05:00"), sleep=lambda s: None)
        self.assertTrue(res["ok"])
        self.assertIn("superseded by music_pause", res["reason"])

    def test_report_since(self):
        outcomes.append({"kind": "request", "request": "old", "outcome": "fail", "reasons": ["x"],
                         "transcript": "t"}, self.path)
        recs = outcomes.read(self.path)
        self.assertEqual(len(outcomes.failures(recs)), 1)
        self.assertEqual(outcomes.failures(recs, since="2999-01-01T00:00:00-05:00"), [])
        self.assertIn("FAIL", outcomes.describe(recs[0]))
        self.assertTrue(outcomes.normalize_since("2h") < outcomes.now_iso())
        self.assertTrue(outcomes.normalize_since("2026-11-27 13:00").startswith("2026-11-27T13:00:00"))


if __name__ == "__main__":
    unittest.main()
