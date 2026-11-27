"""Speech to text for a wake utterance (xAI grok-voice-transcribe).

The always-on recogniser (Vosk) is cheap but mishears whole sentences; this is the
strong pass, run only on the audio after a wake candidate. Stream does it live and
finds the end of the request; transcribe() is the one-shot pass on a whole clip.
"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass

URL = "https://api.x.ai/v1/stt"
MODEL = "grok-voice-transcribe-2.0"


@dataclass(frozen=True)
class Transcript:
    text: str
    end_s: float | None = None  # where the last word ended, in seconds from the start of the audio


def last_word_end(words: list[dict] | None) -> float | None:
    return float(words[-1]["end"]) if words else None


def transcribe(pcm: bytes, *, key: str, rate: int = 24000, keyterms: list[str] = (), timeout: float = 5.0) -> Transcript:
    """Transcript of mono PCM16 audio. Raises on network or API errors."""
    fields = [("model", MODEL), ("language", "en"), ("audio_format", "pcm"), ("sample_rate", str(rate))]
    fields += [("keyterm", t) for t in keyterms]
    b = "nox" + uuid.uuid4().hex
    body = b"".join(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields)
    body += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="clip.pcm"\r\n'
             f"Content-Type: application/octet-stream\r\n\r\n").encode() + pcm + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(URL, data=body, headers={
        "Authorization": f"Bearer {key}", "Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        res = json.load(r)
    return Transcript(res.get("text", "").strip(), last_word_end(res.get("words")))


STREAM_URL = "wss://api.x.ai/v1/stt"


class Stream:
    """Streams one wake utterance to xAI speech to text, starting with its pre-roll.

    `text` is everything finalised so far. The server says when a speaker finished
    (VAD plus Smart Turn, its end-of-turn model), about 0.7 s after the last word;
    `turn_ended` is true while the latest final was one of those. The pre-roll can
    hold a stray turn of its own before "hey Nox", so the caller decides which turn
    end counts. `done` is set when the stream stops, with `error` if it failed.
    """

    def __init__(self, preroll: bytes, *, key: str, rate: int = 24000, keyterms: list[str] = (),
                 endpointing_ms: int = 400, smart_turn: float = 0.5, smart_turn_timeout_ms: int = 1500):
        q = [("sample_rate", rate), ("encoding", "pcm"), ("language", "en"), ("endpointing", endpointing_ms),
             ("smart_turn", smart_turn), ("smart_turn_timeout", smart_turn_timeout_ms)]
        self.url = f"{STREAM_URL}?{urllib.parse.urlencode(q + [('keyterm', t) for t in keyterms])}"
        self.key, self.preroll = key, preroll
        self.text = ""
        self.end_s: float | None = None  # where the last finalised word ended, from the start of the pre-roll
        self.turn_ended = False
        self.error: Exception | None = None
        self.done = threading.Event()
        self._audio: "queue.Queue[bytes | None]" = queue.Queue()
        threading.Thread(target=self._thread, daemon=True).start()

    def feed(self, chunk: bytes) -> None:
        self._audio.put(chunk)

    def close(self) -> None:
        """No more audio. Call it once the clip is decided, so the connection ends."""
        self._audio.put(None)

    def _thread(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception as exc:  # noqa: BLE001 - reported to the caller through .error
            self.error = exc
        finally:
            self.done.set()

    async def _run(self) -> None:
        import websockets
        async with websockets.connect(self.url, additional_headers={"Authorization": f"Bearer {self.key}"},
                                      open_timeout=3, close_timeout=0.5) as ws:
            json.loads(await ws.recv())  # transcript.created: ready for audio
            await ws.send(self.preroll)
            sender = asyncio.create_task(self._send(ws))
            finals: list[str] = []  # chunk finals of the current turn
            try:
                async for raw in ws:
                    ev = json.loads(raw)
                    t = ev.get("type")
                    if t == "transcript.partial" and ev.get("is_final"):
                        self.end_s = last_word_end(ev.get("words")) or self.end_s
                        if ev.get("speech_final"):  # carries the whole turn's text
                            turn, finals = ev.get("text") or " ".join(finals), []
                            self.text, self.turn_ended = f"{self.text} {turn}".strip(), True
                        elif ev.get("text"):
                            finals.append(ev["text"])
                            self.turn_ended = False
                    elif t == "transcript.done":
                        self.text = f"{self.text} {' '.join(finals)}".strip()
                        return
                    elif t == "error":
                        raise RuntimeError(f"stt stream: {ev}")
            finally:
                sender.cancel()

    async def _send(self, ws) -> None:
        while True:
            try:
                chunk = self._audio.get_nowait()
            except queue.Empty:  # polled, so no thread is ever left blocked on the queue
                await asyncio.sleep(0.02)
                continue
            if chunk is None:
                await ws.send(json.dumps({"type": "audio.done"}))  # flush: transcript.done follows
                await asyncio.sleep(2)
                await ws.close()  # the server never sent it
                return
            await ws.send(chunk)
