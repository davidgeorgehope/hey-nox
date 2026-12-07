import io, os, subprocess, sys, tempfile, unittest, zipfile
from pathlib import Path
from unittest import mock
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from heynox import model, outcomes

NAME = model.NAME


def make_model(d: Path, skip: str | None = None) -> Path:
    for rel, data in (("am/final.mdl", b"x"), ("conf/model.conf", b"x"), ("conf/mfcc.conf", b"x"),
                      ("graph/HCLr.fst", b"x"), ("ivector/final.ie", b"x")):
        if skip and rel.startswith(skip):
            continue
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return d


def zip_downloader(skip: str | None = None):
    def dl(url, dest):
        with tempfile.TemporaryDirectory() as t:
            make_model(Path(t) / NAME, skip)
            with zipfile.ZipFile(dest, "w") as z:
                for p in Path(t).rglob("*"):
                    z.write(p, p.relative_to(t))
    return dl


class ModelDirTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.default = self.t / "share" / NAME
        self.legacy = self.t / "cache" / NAME
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def ensure(self, **kw):
        kw.setdefault("env", "")
        return model.ensure(default=self.default, legacy=self.legacy, log=self.logs.append, **kw)

    def test_missing_reports_what_is_absent(self):
        self.assertEqual(model.missing(self.default), list(model.REQUIRED))
        self.default.mkdir(parents=True)  # the 2026-12-06 state: folder there, no model files
        self.assertIn("am/final.mdl", model.missing(self.default))
        self.assertEqual(model.missing(make_model(self.t / "ok")), [])
        self.assertEqual(model.missing(make_model(self.t / "nograph", skip="graph")), ["graph"])

    def test_complete_default_is_used_without_fetching(self):
        make_model(self.default)
        fetcher = mock.Mock()
        self.assertEqual(self.ensure(fetcher=fetcher), self.default)
        fetcher.assert_not_called()

    def test_legacy_cache_copy_is_moved_out_of_cache(self):
        make_model(self.legacy)
        self.assertEqual(self.ensure(fetcher=mock.Mock(side_effect=AssertionError)), self.default)
        self.assertEqual(model.missing(self.default), [])
        self.assertFalse(self.legacy.exists())

    def test_missing_model_is_fetched_atomically(self):
        self.default.mkdir(parents=True)  # empty leftover gets replaced
        d = self.ensure(fetcher=lambda p: model.fetch(p, downloader=zip_downloader(), log=self.logs.append))
        self.assertEqual(d, self.default)
        self.assertEqual(model.missing(d), [])
        self.assertEqual([p.name for p in self.default.parent.iterdir()], [NAME])  # no temp dirs left

    def test_incomplete_download_is_rejected_and_nothing_installed(self):
        with self.assertRaises(model.ModelError):
            self.ensure(fetcher=lambda p: model.fetch(p, downloader=zip_downloader(skip="am"), log=self.logs.append))
        self.assertFalse(self.default.exists())
        self.assertEqual(list(self.default.parent.iterdir()), [])

    def test_network_failure_is_a_clear_model_error(self):
        def boom(url, dest):
            raise OSError("no network")
        with self.assertRaisesRegex(model.ModelError, "could not fetch"):
            self.ensure(fetcher=lambda p: model.fetch(p, downloader=boom, log=self.logs.append))

    def test_pinned_env_dir_is_never_fetched(self):
        with self.assertRaisesRegex(model.ModelError, "HEYNOX_VOSK_MODEL"):
            self.ensure(env=str(self.t / "nope"), fetcher=mock.Mock(side_effect=AssertionError))
        good = make_model(self.t / "pinned")
        self.assertEqual(self.ensure(env=str(good)), good)


class OutageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Path(self.tmp.name)
        self.stamp, self.path = self.t / "stamp", self.t / "outcomes.jsonl"

    def tearDown(self):
        self.tmp.cleanup()

    def rec(self, now):
        return model.record_outage("vosk model unavailable", "missing am/final.mdl", now=now,
                                   stamp=self.stamp, path=self.path, every_s=3600)

    def test_crash_loop_writes_one_line_per_hour(self):
        written = [self.rec(1000 + 3 * i) for i in range(1200)]  # an hour of 3 s restarts
        self.assertEqual(sum(written), 1)
        self.assertTrue(self.rec(1000 + 3600))
        recs = outcomes.read(self.path)
        self.assertEqual([r["kind"] for r in recs], ["voice_error", "voice_error"])
        self.assertIsNone(recs[0]["request"])

    def test_recovery_clears_so_next_outage_is_recorded_at_once(self):
        self.assertTrue(self.rec(1000))
        self.assertTrue(model.clear_outage(self.stamp))
        self.assertTrue(self.rec(1010))
        self.assertFalse(model.clear_outage(self.t / "none"))

    def test_outage_shows_in_report(self):
        model.record_outage("vosk model unavailable", "missing am/final.mdl", stamp=self.stamp, path=self.path)
        out = subprocess.run([sys.executable, "-m", "heynox.outcomes", "report", "--since", "24h"], cwd=ROOT,
                             env={**os.environ, "HEYNOX_OUTCOMES": str(self.path)}, capture_output=True, text=True).stdout
        self.assertIn("1 failure line(s)", out)
        self.assertIn("vosk model unavailable", out)


try:
    from heynox import wake
except ImportError as exc:  # vosk isn't installed off the Mac
    wake = None


@unittest.skipIf(wake is None, "heynox.wake needs vosk")
class WakeStartupTest(unittest.TestCase):
    def test_failed_model_load_records_outage_drains_and_returns_none(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            src = io.BytesIO(b"\0" * wake.CHUNK * 5)
            with mock.patch.object(wake.vmodel, "ensure", side_effect=model.ModelError("missing am/final.mdl")), \
                 mock.patch.object(wake.vmodel, "OUTAGE_STAMP", t / "stamp"), \
                 mock.patch.object(outcomes, "PATH", t / "o.jsonl"), \
                 mock.patch.object(wake, "FAIL_BACKOFF_S", 0.2), \
                 mock.patch.object(wake.voice, "log"):
                self.assertIsNone(wake.load_model(src, from_stdin=True))
            self.assertEqual(src.read(), b"")  # the mic feed was drained, so nox-ear never blocks
            recs = outcomes.read(t / "o.jsonl")
            self.assertEqual([r["kind"] for r in recs], ["voice_error"])
            self.assertIn("missing am/final.mdl", recs[0]["error"])

    def test_good_model_loads_and_clears_outage(self):
        with tempfile.TemporaryDirectory() as t:
            stamp = Path(t) / "stamp"
            stamp.write_text("1")
            with mock.patch.object(wake.vmodel, "ensure", return_value=Path(t)), \
                 mock.patch.object(wake, "Model", return_value="M"), \
                 mock.patch.object(wake.vmodel, "OUTAGE_STAMP", stamp), \
                 mock.patch.object(wake.voice, "log"):
                self.assertEqual(wake.load_model(io.BytesIO(), from_stdin=False), "M")
            self.assertFalse(stamp.exists())
