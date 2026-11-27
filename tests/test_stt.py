import io, json, sys, unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from heynox import stt


class TranscribeTest(unittest.TestCase):
    def test_sends_raw_pcm_with_keyterms_and_returns_the_text(self):
        sent = {}

        def fake_urlopen(req, timeout):
            sent["req"], sent["timeout"] = req, timeout
            return io.BytesIO(json.dumps({"text": " Hey Nox, stop the music. ", "words": [{"text": "Hey", "start": 0.5, "end": 0.7}, {"text": "music.", "start": 1.6, "end": 2.05}]}).encode())

        with mock.patch.object(stt.urllib.request, "urlopen", fake_urlopen):
            t = stt.transcribe(b"\x01\x02" * 100, key="k", keyterms=["Nox"], timeout=3)
        self.assertEqual((t.text, t.end_s), ("Hey Nox, stop the music.", 2.05))
        req = sent["req"]
        self.assertEqual(req.full_url, "https://api.x.ai/v1/stt")
        self.assertEqual(req.get_header("Authorization"), "Bearer k")
        body = req.data
        for field, value in [("audio_format", b"pcm"), ("sample_rate", b"24000"), ("keyterm", b"Nox"), ("language", b"en")]:
            self.assertIn(f'name="{field}"\r\n\r\n'.encode() + value, body)
        self.assertLess(body.index(b'name="keyterm"'), body.index(b'name="file"'))  # the API wants the file last
        self.assertIn(b"\x01\x02" * 100, body)
        self.assertEqual(sent["timeout"], 3)


if __name__ == "__main__":
    unittest.main()
