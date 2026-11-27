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
            self.assertEqual(match_media(text), ("youtube_play", {"query": query}), text)

    def test_stop_requests(self):
        for t in ["stop the music", "pause the video", "stop youtube", "turn off the music",
                  "hey nox stop the song"]:
            self.assertEqual(match_media(t), ("youtube_stop", {}), t)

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


if __name__ == "__main__":
    unittest.main()
