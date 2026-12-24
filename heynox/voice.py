"""One Nox voice conversation on Grok Voice (speech to speech over WebSocket).

Started once per wake word. Streams mic audio to Grok Voice, plays the reply,
runs skills / the Grok CLI fallback for tool calls, and ends itself when the
exchange is over so the wake word takes over again.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

import websockets

from . import outcomes
from .audio import HelperAudio, SimulatedAudio
from .fallback import ask_grok
from .skills import Library, SkillResult

REPO = Path(__file__).resolve().parents[1]
CONFIG = Path(os.environ.get("HEYNOX_CONFIG", Path.home() / ".config/hey-nox"))
LOCAL_SKILLS = Path(os.environ.get("HEYNOX_SKILLS", CONFIG / "skills"))
LOG = Path(os.environ.get("HEYNOX_LOG", Path.home() / "Library/Logs/hey-nox.log"))
OUTBOX = Path(os.environ.get("HEYNOX_OUTBOX", CONFIG / "outbox"))  # finished background jobs waiting to be spoken
JOBS = Path(os.environ.get("HEYNOX_JOBS", CONFIG / "jobs"))  # queued / running background jobs


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


MODEL = env("HEYNOX_MODEL", "grok-voice-3.0")
VOICE = env("HEYNOX_VOICE", "rex")
NAME = env("HEYNOX_NAME", "Nox")
REASONING = env("HEYNOX_REASONING", "none")  # "none" = fastest replies; "high" = smarter
FIRST_TURN_S = float(env("HEYNOX_FIRST_TURN_S", "8"))
FOLLOWUP_S = float(env("HEYNOX_FOLLOWUP_S", "6"))
QUESTION_FOLLOWUP_S = float(env("HEYNOX_QUESTION_FOLLOWUP_S", "10"))
MAX_S = float(env("HEYNOX_MAX_S", "300"))
HANGOVER_S = float(env("HEYNOX_HANGOVER_S", "0.35"))
BARGE_IN = env("HEYNOX_BARGE_IN", "0") == "1"
KEYTERMS = [t.strip() for t in env("HEYNOX_KEYTERMS", "Nox,drum and bass").split(",") if t.strip()]
ACK = env("HEYNOX_ACK", "/System/Library/Sounds/Tink.aiff")
END_CUE = env("HEYNOX_END_CUE", "/System/Library/Sounds/Bottle.aiff")


def log(msg: str) -> None:
    line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(line + "\n")


def load_key() -> str:
    key = os.environ.get("XAI_API_KEY", "").strip()
    if key:
        return key
    envfile = CONFIG / "env"
    if envfile.exists():
        for line in envfile.read_text().splitlines():
            k, _, v = line.partition("=")
            if k.strip() == "XAI_API_KEY" and v.strip():
                return v.strip().strip('"')
    ref = os.environ.get("HEYNOX_OP_REF")  # e.g. op://Vault/xAI API key/credential
    if ref:
        out = subprocess.run(["op", "read", ref], capture_output=True, text=True, timeout=20)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    raise RuntimeError(f"No XAI_API_KEY (env, {envfile}, or HEYNOX_OP_REF)")


def instructions(library: Library) -> str:
    now = dt.datetime.now().astimezone()
    persona_file = CONFIG / "persona.md"
    persona = persona_file.read_text().strip() if persona_file.exists() else (
        f"You are {NAME}, a witty home voice assistant with dry humour.")
    return f"""{persona}

# Situation
You talk out loud through a speaker in the house. It is {now:%A %d %B %Y, %H:%M} ({now.tzname()}).
Replies are spoken: keep them to one to three short sentences, no lists, no markdown, no narrating your tools.
Ignore TV audio, background chatter and fragments that are not addressed to you; if you didn't catch a clear request, say nothing.

# Tools
For anything in the house or on this computer, use a skill first. Available skills:
{library.catalog() or '- (none yet)'}
Call run_skill with the skill name and args, using only the argument values the skill lists. Play any music (genres, artists, songs, albums, playlists, "something to relax to") with music_play, which uses Apple Music; pause, resume and skip with music_pause, music_resume and music_next. Use youtube_play only when the user asks for a video. For skills that start media (like music_play) say a two-word heads-up such as "On it." first, since they take a few seconds. Answer general knowledge yourself, and use web_search or x_search yourself for quick facts, news, sports and weather (the home location is in your persona). Only when a request needs this computer, the owner's files and notes, or real multi-step work that no skill covers, call ask_grok straight away with the full request in plain self-contained words. Don't say anything before calling it: ask_grok returns at once, queues the work in the background, and tells you the exact words to say. The answer is announced out loud later, when the job is done, so after that one sentence call end_conversation.

# Waking
The conversation starts when someone says "hey Nox". Your first turn is that audio or its transcript, often with the request straight after the name. Answer the request. If they only said your name, reply "Yes?" and nothing more.

# Ending
This is a wake-word speaker, not a chat. When the exchange is complete (question answered, action confirmed, thanks or goodbye), give your short reply and call end_conversation in the same response. Never call end_conversation without speaking first, unless told to stop listening. Don't ask "anything else?". Only keep the conversation open when you genuinely need an answer, and then end with a clear question."""


TOOLS = [
    {"type": "web_search"},
    {"type": "x_search"},
    {"type": "function", "name": "end_conversation",
     "description": "Stop listening and go back to waiting for the wake word.",
     "parameters": {"type": "object", "properties": {}}},
    {"type": "function", "name": "run_skill",
     "description": "Run one of the listed skills. Returns what to tell the user.",
     "parameters": {"type": "object", "properties": {
         "name": {"type": "string", "description": "Skill name from the list."},
         "args": {"type": "object", "description": "Skill arguments by name, if any."}},
         "required": ["name"]}},
    {"type": "function", "name": "ask_grok",
     "description": "Queue a task no skill covers for the Grok agent on this computer. Returns immediately; the result is announced out loud when it finishes.",
     "parameters": {"type": "object", "properties": {
         "request": {"type": "string", "description": "The full request, self-contained."}},
         "required": ["request"]}},
]


def cue(path: str, volume: float = 0.5) -> None:
    if path and Path(path).exists():
        subprocess.Popen(["afplay", "-v", str(volume), path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Preroll:
    """Mic audio handed over on stdin by the wake detector until our own mic is up.

    With keep_live=True (tests) it keeps collecting after take() and serves the
    rest as the simulated microphone, so a run-on request survives the handoff.
    """

    def __init__(self, keep_live: bool = False) -> None:
        self.chunks: list[bytes] = []
        self.live: "queue.Queue[bytes]" = queue.Queue()
        self.active = True
        self.keep_live = keep_live
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        while True:
            data = sys.stdin.buffer.read1(65536)
            if not data:
                return
            with self._lock:
                if self.active:
                    self.chunks.append(data)
                elif self.keep_live:
                    self.live.put(data)
                else:
                    return

    def take(self) -> bytes:
        with self._lock:
            self.active = False
            return b"".join(self.chunks)


class Session:
    def __init__(self, ws, audio, library: Library, rec: outcomes.Recorder | None = None):
        self.ws, self.audio, self.library = ws, audio, library
        self.rec = rec or outcomes.Recorder("simulate", spawn_checks=False, path=Path("/dev/null"))
        self.started = time.time()
        self.deadline = self.started + FIRST_TURN_S
        self.response_active = False
        self.tools_in_flight = 0
        self.user_speaking = False
        self.ending = False
        self.mute_until = 0.0
        self.after_speech: list[str] = []
        self.reply_text = ""
        self.t_speech_stop: float | None = None
        self.first_action_from: float | None = None  # end of the wake utterance, until the first tool call
        self.awaiting_heard = False  # connected early; the wake listener is still transcribing
        self.latencies: list[float] = []
        self.done = asyncio.Event()
        self.end_reason = ""
        self.sent_chunks = 0
        self.peak = 0

    async def send(self, event: dict) -> None:
        await self.ws.send(json.dumps(event))

    async def configure(self) -> None:
        await self.send({"type": "session.update", "session": {
            "instructions": instructions(self.library),
            "voice": VOICE,
            "reasoning": {"effort": REASONING},
            "turn_detection": {"type": "server_vad"},
            "tools": TOOLS,
            "audio": {
                "input": {"format": {"type": "audio/pcm", "rate": 24000},
                          "transcription": {"keyterms": KEYTERMS, "language_hint": "en"}},
                "output": {"format": {"type": "audio/pcm", "rate": 24000}}},
        }})

    def mic_open(self) -> bool:
        if self.ending or self.awaiting_heard:
            return False
        if BARGE_IN and getattr(self.audio, "vp_active", False):
            return True
        return not (self.audio.speaking or self.response_active) and time.time() >= self.mute_until

    async def await_heard(self, heard_future: asyncio.Future | None = None) -> None:
        """Wait for the wake listener's transcript and answer it as the first turn."""
        self.awaiting_heard, self.deadline = True, float("inf")
        if heard_future is not None:
            msg = await heard_future
        else:
            msg = await _start_heard_reader()
        if not msg or not msg.get("text"):
            log("wake clip was not for Nox; closing")
            self.finish("not addressed")
            return
        log(f"heard (wake clip): {msg['text']!r}")
        self.rec.wake(msg["text"], msg.get("vosk"))
        self.t_speech_stop = self.first_action_from = float(msg.get("speech_end") or time.time())
        await self.send({"type": "conversation.item.create", "item": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": msg["text"]}]}})
        self.response_active = True
        await self.send({"type": "response.create"})
        self.awaiting_heard, self.deadline = False, time.time() + FIRST_TURN_S

    async def send_preroll(self, pcm: bytes) -> None:
        """Audio from just before/while the wake phrase was said, as the first thing heard."""
        for i in range(0, len(pcm), 9600):
            await self.send({"type": "input_audio_buffer.append",
                             "audio": base64.b64encode(pcm[i:i + 9600]).decode()})
        log(f"preroll: sent {len(pcm) / 48000:.1f}s of wake audio")

    async def pump_mic(self) -> None:
        async for chunk in self.audio.frames():
            level = max(abs(int.from_bytes(chunk[i:i + 2], "little", signed=True)) for i in range(0, len(chunk), 40))
            self.peak = max(self.peak, level)
            if self.mic_open():
                self.sent_chunks += 1
                await self.send({"type": "input_audio_buffer.append",
                                 "audio": base64.b64encode(chunk).decode()})

    async def watch_playback(self) -> None:
        was_speaking = False
        while not self.done.is_set():
            await asyncio.sleep(0.05)
            speaking = self.audio.speaking
            if was_speaking and not speaking:
                self.mute_until = time.time() + HANGOVER_S
                if self.ending and not self.response_active:
                    self.finish("end_conversation")
                elif not self.response_active and not self.tools_in_flight:
                    wait = QUESTION_FOLLOWUP_S if self.reply_text.rstrip().endswith("?") else FOLLOWUP_S
                    self.deadline = time.time() + wait
            was_speaking = speaking
            idle = not (speaking or self.response_active or self.tools_in_flight or self.user_speaking)
            if idle and self.ending:
                self.finish("end_conversation")
            elif idle and time.time() > self.deadline:
                self.finish("no follow-up")
            elif time.time() - self.started > MAX_S:
                self.finish("max length")

    def finish(self, reason: str) -> None:
        if not self.done.is_set():
            self.end_reason = reason
            self.done.set()

    async def handle_tool(self, name: str, call_id: str, raw_args: str) -> None:
        try:
            args = json.loads(raw_args or "{}")
        except json.JSONDecodeError:
            args = {}
        t0 = time.time()
        if self.first_action_from is not None:
            log(f"latency: first action ({name}) {t0 - self.first_action_from:.2f}s after end of speech")
            self.first_action_from = None
        if name == "end_conversation":
            self.ending = True
            await self.send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call_id, "output": "ok"}})
            return
        self.tools_in_flight += 1
        try:
            if name == "run_skill":
                result = await asyncio.to_thread(self.library.run, str(args.get("name", "")), args.get("args") or {})
            elif name == "ask_grok":
                result = await ask_grok(str(args.get("request", "")), self.library,
                                        skills_dir=LOCAL_SKILLS, cwd=Path(env("HEYNOX_GROK_CWD", str(Path.home()))),
                                        jobs=JOBS, log=log)
            else:
                result = SkillResult(False, f"Unknown tool {name}.")
        except Exception as exc:  # a broken skill must not kill the conversation
            result = SkillResult(False, f"{name} failed: {exc}")
        self.after_speech += result.after_speech
        log(f"tool {name} {json.dumps(args)[:200]} -> ok={result.ok} {result.text[:300]!r} ({time.time() - t0:.1f}s)")
        try:
            skill, skill_args = result.ran or (None, None)
            spec = self.library.skills.get(skill) if skill else None
            self.rec.tool(name, args, ok=result.ok, text=result.text, duration_s=time.time() - t0, skill=skill,
                          skill_args=skill_args, queued=result.queued, verify_after=spec.verify_after if spec else None)
        except Exception as exc:  # noqa: BLE001 - the outcome log must never break a conversation
            log(f"outcomes: {exc!r}")
        try:
            await self.send({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call_id, "output": result.text}})
            # Let any heads-up finish playing before the answer starts (no overlap).
            await self.audio.drained.wait()
            self.response_active = True  # until response.done; keeps the idle timer off
            await self.send({"type": "response.create"})
            if result.queued:
                self.ending = True  # say the heads-up, then hand the mic back to the wake word
        finally:
            self.tools_in_flight -= 1

    async def receive(self) -> None:
        async for raw in self.ws:
            ev = json.loads(raw)
            t = ev.get("type", "")
            if t == "response.output_audio.delta":
                if self.t_speech_stop is not None:
                    self.latencies.append(time.time() - self.t_speech_stop)
                    log(f"latency: first audio {self.latencies[-1]:.2f}s after end of speech")
                    self.t_speech_stop = None
                self.audio.play(base64.b64decode(ev["delta"]))
            elif t == "input_audio_buffer.speech_started":
                self.user_speaking = True
                self.deadline = time.time() + 30
                if BARGE_IN and self.audio.speaking:
                    log("barge-in: cutting Nox off")
                    self.audio.flush()
                    await self.send({"type": "response.cancel"})
            elif t == "input_audio_buffer.speech_stopped":
                self.user_speaking = False
                self.t_speech_stop = time.time()
            elif t == "conversation.item.input_audio_transcription.completed":
                log(f"heard: {ev.get('transcript', '')!r}")
                self.rec.heard_text(ev.get("transcript", ""))
            elif t == "response.created":
                self.response_active = True
                self.reply_text = ""
            elif t == "response.output_audio_transcript.done":
                self.reply_text = ev.get("transcript", "")
                log(f"{NAME}: {self.reply_text!r}")
                self.rec.reply(self.reply_text)
            elif t == "response.function_call_arguments.done":
                asyncio.create_task(self.handle_tool(ev.get("name", ""), ev.get("call_id", ""), ev.get("arguments", "")))
            elif t == "response.done":
                self.response_active = False
                end_utterance = getattr(self.audio, "end_utterance", None)
                if end_utterance:
                    end_utterance()
                if not self.audio.speaking and not self.tools_in_flight and not self.ending:
                    self.deadline = time.time() + FOLLOWUP_S
            elif t == "error":
                log(f"api error: {ev.get('error')}")
                self.rec.error(ev.get("error"))
        self.finish("socket closed")


def announcement(files: list[Path]) -> str:
    """The note that makes Nox speak first: finished background jobs and what they found."""
    items = []
    for f in files:
        try:
            job = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        status = "finished" if job.get("ok") else "failed"
        items.append(f"- You were asked: {job.get('request', '')[:300]}\n  Job {status} after "
                     f"{job.get('duration_s', '?')}s. Result: {str(job.get('text', ''))[:1500]}")
    return ("[Background update, not spoken by the user.] Work you queued earlier is done:\n" + "\n".join(items) +
            "\nTell the user now, in one or two short spoken sentences per job, starting with a natural lead-in "
            "like \"Okay, about that...\". Then call end_conversation in the same response, unless you need an answer.")


def _start_heard_reader(stream=None) -> asyncio.Future:
    """Read one JSON transcript line from stdin on a daemon thread so early exit never blocks shutdown."""
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    src = sys.stdin if stream is None else stream

    def reader() -> None:
        try:
            line = src.readline()
            msg = json.loads(line) if line and line.strip() else None
        except Exception:  # noqa: BLE001
            msg = None
        if not loop.is_closed():
            loop.call_soon_threadsafe(lambda: None if fut.done() else fut.set_result(msg))

    threading.Thread(target=reader, daemon=True).start()
    return fut


async def _startup_with_heard(connect_coro, audio, *, stream=None) -> tuple[object | None, asyncio.Future]:
    """Connect and start audio while watching stdin for early cancellation of a speculative prewarm."""
    heard_fut = _start_heard_reader(stream)
    connect_task = asyncio.ensure_future(connect_coro)
    audio_task = asyncio.create_task(audio.start())

    async def cleanup_startup() -> None:
        for t in (connect_task, audio_task):
            if not t.done():
                t.cancel()
        results = await asyncio.gather(connect_task, audio_task, return_exceptions=True)
        ws_res = results[0]
        if ws_res is not None and not isinstance(ws_res, BaseException) and hasattr(ws_res, "close"):
            try:
                await ws_res.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            await audio.close()
        except Exception:  # noqa: BLE001
            pass

    startup = {connect_task, audio_task}
    while any(not t.done() for t in startup):
        pending = {t for t in startup if not t.done()}
        if not heard_fut.done():
            pending.add(heard_fut)
        done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        if heard_fut.done():
            msg = heard_fut.result()
            if not msg or not msg.get("text"):
                await cleanup_startup()
                return None, heard_fut
        for t in done & startup:
            if t.exception() is not None:
                await cleanup_startup()
                # If stdin already closed with no wake text right as startup failed, treat as cancelled.
                if heard_fut.done():
                    msg = heard_fut.result()
                    if not msg or not msg.get("text"):
                        return None, heard_fut
                raise t.exception()
    if heard_fut.done():
        msg = heard_fut.result()
        if not msg or not msg.get("text"):
            await cleanup_startup()
            return None, heard_fut
    return connect_task.result(), heard_fut


async def run(sim: list[str] | None, sim_out: Path | None, preroll_stdin: bool = False,
              announce: list[Path] | None = None, heard_stdin: bool = False) -> int:
    t0 = time.time()
    preroll = Preroll(keep_live=sim is not None) if preroll_stdin else None
    library = Library([REPO / "skills", LOCAL_SKILLS])
    key = load_key()
    if sim is not None:
        os.environ["HEYNOX_SILENT"] = "1"
        audio = SimulatedAudio(sim, sim_out or Path("/tmp/hey-nox-sim.wav"), log=log, live=preroll.live if preroll else None)
    else:
        if os.environ.get("HEYNOX_SILENT") != "1" and not preroll and not announce and not heard_stdin:
            cue(ACK, 0.6)
        tapo_room = os.environ.get("HEYNOX_TAPO_ROOM", "").strip()
        if tapo_room:  # room prototype: camera mic in, camera speaker out
            from .tapo_audio import TapoRoomAudio
            audio = TapoRoomAudio(tapo_room, log=log)
        else:
            audio = HelperAudio(Path(env("HEYNOX_AUDIO_HELPER", str(REPO / "build/nox-audio"))),
                                voice_processing=env("HEYNOX_VP", "0") == "1", log=log)
    connect = websockets.connect(f"wss://api.x.ai/v1/realtime?model={MODEL}",
                                 additional_headers={"Authorization": f"Bearer {key}"},
                                 max_size=16 * 1024 * 1024, close_timeout=1)
    heard_future: asyncio.Future | None = None
    if heard_stdin:
        ws, heard_future = await _startup_with_heard(connect, audio)
        if ws is None:
            log("wake clip was not for Nox; closing")
            return 0
    else:
        ws, _ = await asyncio.gather(connect, audio.start())
    mode = "simulate" if sim is not None else "announce" if announce else "wake" if heard_stdin else "handoff"
    rec = outcomes.Recorder(mode, skill_dirs=[REPO / "skills", LOCAL_SKILLS])
    session = Session(ws, audio, library, rec)
    tasks = []
    try:
        await session.configure()
        if preroll:
            await audio.discard_backlog()  # our own mic's frames from before now are inside the preroll
            await session.send_preroll(preroll.take())
        log(f"session up in {time.time() - t0:.2f}s model={MODEL} voice={VOICE} skills={len(library.skills)} "
            f"aec={getattr(audio, 'vp_active', False)} barge_in={BARGE_IN}")
        tasks = [asyncio.create_task(c) for c in (session.receive(), session.pump_mic(), session.watch_playback())]
        if heard_stdin:
            await session.await_heard(heard_future)
        if announce:
            session.deadline = time.time() + 30
            await session.send({"type": "conversation.item.create", "item": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": announcement(announce)}]}})
            session.response_active = True
            await session.send({"type": "response.create"})
            log(f"announcing {len(announce)} finished job(s) by voice")
        await session.done.wait()
    finally:
        try:
            rec.finish(session.end_reason or "error")
        except Exception as exc:  # noqa: BLE001
            log(f"outcomes: {exc!r}")
        for task in tasks:
            task.cancel()
        await ws.close()
        await audio.close()
        if (sim is None and os.environ.get("HEYNOX_SILENT") != "1" and session.end_reason != "not addressed"
                and not os.environ.get("HEYNOX_TAPO_ROOM")):  # no Mac mini chimes for a camera room
            cue(END_CUE, 0.3)
        for cmd in session.after_speech:
            log(f"after speech: {cmd}")
            subprocess.Popen(shlex.split(cmd), start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log(f"mic: sent {session.sent_chunks} chunks, peak level {session.peak}")
        lat = ", ".join(f"{x:.2f}" for x in session.latencies) or "n/a"
        log(f"session ended after {time.time() - session.started:.1f}s ({session.end_reason}); latencies [{lat}]")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description="One Nox voice conversation.")
    p.add_argument("--simulate", nargs="+", metavar="UTTERANCE",
                   help="Silent test: inject these as speech, write replies to --out.")
    p.add_argument("--out", type=Path, help="wav for simulated replies")
    p.add_argument("--once", action="store_true", help="(accepted for wake-listener compatibility)")
    p.add_argument("--preroll-stdin", action="store_true",
                   help="start with the wake phrase audio the wake detector writes on stdin")
    p.add_argument("--announce", nargs="+", type=Path, metavar="FILE",
                   help="speak these finished background jobs (outbox files) first, then listen briefly")
    p.add_argument("--heard-stdin", action="store_true",
                   help="connect now, then answer the wake utterance's transcript, a JSON line on stdin "
                        '({"text": ..., "speech_end": epoch}); an empty line or EOF ends quietly')
    p.add_argument("--no-mic", action="store_true", help="simulated mic with no utterances (tests)")
    a = p.parse_args()
    try:
        return asyncio.run(run([] if a.no_mic and not a.simulate else a.simulate, a.out, a.preroll_stdin, a.announce, a.heard_stdin))
    except Exception as exc:
        log(f"fatal: {exc!r}")
        try:
            outcomes.append({"kind": "voice_error", "request": None, "error": f"fatal: {exc!r}"[:500]})
        except OSError:
            pass
        if a.simulate is None and not a.no_mic and not a.announce and not a.heard_stdin and os.environ.get("HEYNOX_SILENT") != "1":
            subprocess.run(["say", "Sorry, my voice connection failed."], check=False)
        return 1


if __name__ == "__main__":
    sys.exit(main())
