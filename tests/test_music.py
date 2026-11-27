import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills"))
import music

R = lambda kind, title, by="", url=None: {"kind": kind, "title": title, "by": by, "url": url or f"https://music.apple.com/us/{kind}/x/1"}


class MusicChoiceTest(unittest.TestCase):
    def test_clean(self):
        self.assertEqual(music.clean("some country and western"), "country and western")
        self.assertEqual(music.clean("Hybrid Minds on Apple Music please"), "hybrid minds")
        self.assertEqual(music.clean("some drum & bass"), "drum and bass")

    def test_drum_and_bass_spellings_go_to_liquid(self):
        for q in ["drum and bass", "drum n bass", "dnb", "drummer beats", "drum beats", "liquid", "drum and base",
                  "some liquid drum and bass"]:
            self.assertTrue(music.DNB.search(music.clean(q)), q)
        for q in ["country and western", "bass guitar solos", "jazz", "sub focus"]:
            self.assertFalse(music.DNB.search(music.clean(q)), q)

    def test_pick(self):
        country = [R("appleCurator", "Apple Music Country"), R("playlist", "Outlaw Country Essentials", "Apple Music Country"),
                   R("radioStation", "Country Station"), R("artist", "George Strait")]
        self.assertEqual(music.pick("country and western", country)["title"], "Outlaw Country Essentials")
        artist = [R("song", "Multicolour", "Grace Barton"), R("artist", "Grace Barton"), R("playlist", "Liquid")]
        self.assertEqual(music.pick("grace barton", artist)["kind"], "artist")
        song = [R("song", "Bohemian Rhapsody", "Queen"), R("artist", "Queen"), R("playlist", "Queen Essentials")]
        self.assertEqual(music.pick("bohemian rhapsody", song)["kind"], "song")
        self.assertEqual(music.pick("queen bohemian rhapsody", song)["kind"], "song")
        self.assertIsNone(music.pick("x", [R("musicVideo", "x"), R("radioStation", "x")]))

    def test_music_url(self):
        self.assertEqual(music.music_url("https://music.apple.com/us/playlist/a/pl.1"), "music://music.apple.com/us/playlist/a/pl.1")


if __name__ == "__main__":
    unittest.main()
