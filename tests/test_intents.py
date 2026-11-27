import asyncio, stat, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox.fallback import ask_grok
from heynox.intents import match_media
from heynox.skills import Library


class MatchMediaTest(unittest.TestCase):
    def test_genre_play_requests(self):
        cases = {
            "play some country music": "country music",
            "play some country and western": "country and western",
            "hey nox, play some country music": "country music",
            "hey dogs play some country and western": "country and western",
            "hey dogs play some cut your was done on you tube": "cut your was done",
            "put on some jazz": "jazz",
            "listen to some classic rock": "classic rock",
            "can you play some blues please": "blues",
            "play the beatles on youtube": "the beatles",
            "play johnny cash": "johnny cash",
            "please play a johnny cash playlist": "a johnny cash playlist",
        }
        for text, query in cases.items():
            self.assertEqual(match_media(text), ("music_play", {"query": query}), text)

    def test_drum_and_bass_and_the_mishearing(self):
        self.assertEqual(match_media("Hey Nox, can you play some drummer beats on YouTube?"),
                         ("music_play", {"query": "drummer beats"}))
        self.assertEqual(match_media("put on some drum and bass"), ("music_play", {"query": "drum and bass"}))
        self.assertEqual(match_media("play hybrid minds on apple music"), ("music_play", {"query": "hybrid minds"}))

    def test_explicit_video_goes_to_youtube(self):
        self.assertEqual(match_media("play the bohemian rhapsody video on youtube"),
                         ("youtube_play", {"query": "the bohemian rhapsody video"}))

    def test_stop_requests(self):
        for t in ["stop the music", "turn off the music", "hey nox stop the song", "pause the music"]:
            self.assertEqual(match_media(t), ("music_pause", {}), t)
        for t in ["pause the video", "stop youtube"]:
            self.assertEqual(match_media(t), ("youtube_stop", {}), t)

    def test_skip_and_resume(self):
        self.assertEqual(match_media("next song"), ("music_next", {}))
        self.assertEqual(match_media("hey nox skip this one"), ("music_next", {}))
        self.assertEqual(match_media("resume the music"), ("music_resume", {}))

    def test_youtube_only_when_music_skills_are_missing(self):
        yt = {"youtube_play", "youtube_stop"}
        self.assertEqual(match_media("play some jazz", available=yt), ("youtube_play", {"query": "jazz"}))
        self.assertEqual(match_media("stop the music", available=yt), ("youtube_stop", {}))
        self.assertIsNone(match_media("next song", available=yt))
        both = yt | {"music_play", "music_pause"}
        self.assertEqual(match_media("play some jazz", available=both), ("music_play", {"query": "jazz"}))

    def test_non_media_play_is_ignored(self):
        for t in ["play a game", "play with the kids", "play outside", "play ball",
                  "is the pool pump on", "tidy my downloads", "lock the smoker",
                  "stop the pool pump", "what's the weather"]:
            self.assertIsNone(match_media(t), t)


class AskGrokRoutesMediaTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        play = d / "youtube_play.sh"
        play.write_text(
            "#!/bin/sh\n# nox-skill: youtube_play\n"
            "# description: Play a song, artist, genre, playlist or video on YouTube, "
            "including requests like 'play some country music' or 'play some country and western'.\n"
            "# args: query:str Song, artist, genre or video to play\n# side-effects: yes\n"
            "echo \"Playing $NOX_ARG_QUERY on YouTube.\"\n"
        )
        play.chmod(play.stat().st_mode | stat.S_IXUSR)
        stop = d / "youtube_stop.sh"
        stop.write_text(
            "#!/bin/sh\n# nox-skill: youtube_stop\n"
            "# description: Pause or stop the YouTube video that is playing.\n"
            "# side-effects: yes\necho Stopped the video.\n"
        )
        stop.chmod(stop.stat().st_mode | stat.S_IXUSR)
        self.lib = Library([d])
        self.jobs = d / "jobs"

    def tearDown(self):
        self.tmp.cleanup()

    def test_genre_request_runs_youtube_play_not_the_queue(self):
        res = asyncio.run(ask_grok(
            "play some country music", self.lib,
            skills_dir=Path(self.tmp.name), cwd=Path(self.tmp.name), jobs=self.jobs,
        ))
        self.assertFalse(res.queued)
        self.assertTrue(res.ok)
        self.assertEqual(res.text, "Playing country music on YouTube.")
        self.assertFalse(self.jobs.exists())

    def test_country_and_western_and_stop(self):
        res = asyncio.run(ask_grok(
            "play some country and western", self.lib,
            skills_dir=Path(self.tmp.name), cwd=Path(self.tmp.name), jobs=self.jobs,
        ))
        self.assertEqual(res.text, "Playing country and western on YouTube.")
        res = asyncio.run(ask_grok(
            "stop the music", self.lib,
            skills_dir=Path(self.tmp.name), cwd=Path(self.tmp.name), jobs=self.jobs,
        ))
        self.assertEqual(res.text, "Stopped the video.")


class AskGrokPrefersMusicTest(AskGrokRoutesMediaTest):
    def setUp(self):
        super().setUp()
        d = Path(self.tmp.name)
        for name, (hook, body) in {"music_play": ("# verify-after: 60\n", 'echo "Playing $NOX_ARG_QUERY in Apple Music."'),
                                   "music_pause": ("", "echo Paused the music.")}.items():
            p = d / f"{name}.sh"
            p.write_text(f"#!/bin/sh\n# nox-skill: {name}\n# description: {name}\n{hook}{body}\n")
            p.chmod(p.stat().st_mode | stat.S_IXUSR)
        self.lib = Library([d])

    def ask(self, text):
        return asyncio.run(ask_grok(text, self.lib, skills_dir=Path(self.tmp.name),
                                    cwd=Path(self.tmp.name), jobs=self.jobs))

    def test_genre_request_runs_youtube_play_not_the_queue(self):
        res = self.ask("play some country music")
        self.assertEqual(res.text, "Playing country music in Apple Music.")
        self.assertEqual(res.ran, ("music_play", {"query": "country music"}))
        self.assertFalse(self.jobs.exists())

    def test_country_and_western_and_stop(self):
        self.assertEqual(self.ask("play some country and western").text, "Playing country and western in Apple Music.")
        self.assertEqual(self.ask("stop the music").text, "Paused the music.")
        self.assertEqual(self.lib.skills["music_play"].verify_after, 60)
        self.assertIsNone(self.lib.skills["music_pause"].verify_after)


if __name__ == "__main__":
    unittest.main()
