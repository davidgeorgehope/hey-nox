"""Fallback for anything no skill covers: hand the task to the Grok CLI agent.

Order: a play/pause/skip-music request runs music_play / music_pause / music_next
directly (youtube_play / youtube_stop when the music skills are missing).
A confident skill match (BM25, no-arg skill) also runs directly. Otherwise the
request is queued as a background job and the call returns at once, so Nox can
say "this will take a little longer" instead of going quiet. A detached worker
(heynox.worker) runs Grok CLI with the closest skills as hints, asks it to save a
parameterized skill when the job is likely to recur, and drops the answer in the
outbox; the wake listener then opens a short spoken session to deliver it, even
if the original conversation is long over. Any number of jobs can be queued.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

from .intents import match_media
from .skills import Library, SkillResult

GROK_BIN = os.environ.get("HEYNOX_GROK_BIN", str(Path.home() / ".grok/bin/grok"))
GROK_MODEL = os.environ.get("HEYNOX_GROK_MODEL", "grok-4.7")
GROK_EFFORT = os.environ.get("HEYNOX_GROK_EFFORT", "low")
GROK_AGENT = os.environ.get("HEYNOX_GROK_AGENT", "grok")
GROK_CONTEXT = os.environ.get("HEYNOX_GROK_CONTEXT", "")
JOB_TIMEOUT_S = float(os.environ.get("HEYNOX_GROK_TIMEOUT_S", "600"))
ACK_LINE = "This'll take a little longer since I haven't learned that skill yet, but I'm on it."
QUEUED = (f'Queued, running in the background. Say exactly this and nothing else: "{ACK_LINE}" '
          "The answer will be announced out loud when it is done.")

PROMPT = """You are the hands of Nox, a home voice assistant on this Mac. Do this task for the user, then finish with one line starting "ANSWER:" followed by one or two short plain spoken sentences (no markdown, no lists) giving the result. Don't narrate while you work.

Task: {task}
{context}{hints}
Be quick: go straight for the most likely place or command. Ask nothing back; if something truly needs a decision, say so in your reply. Don't do anything destructive or irreversible (deleting, buying, messaging other people) unless the task explicitly asks for exactly that.

If this kind of task is likely to come up again and you finished it with a deterministic command, save it as a reusable skill: an executable file {skills_dir}/<name>.sh (or .py) whose first lines are
# nox-skill: <snake_case_name>
# description: <one line saying what it does>
# args: <name>:<str|int|float|bool> <help>   (one line per argument; omit if none)
# side-effects: <yes|no>
Arguments arrive as env vars NOX_ARG_<NAME>. The script prints the sentence Nox should say. Only save it if every input that varies is an argument, never put secrets in it, and don't mention saving it in your reply."""


def run_grok(task: str, library: Library, *, skills_dir: Path, cwd: Path) -> SkillResult:
    near = library.search(task, k=3)
    hints = ""
    if near:
        hints = "Existing skills that might help (run them directly if they fit):\n" + "\n".join(
            f"- {s.path} {s.signature()}: {s.description}" for _, s in near) + "\n"
    context = f"Context: {GROK_CONTEXT}\n" if GROK_CONTEXT else ""
    skills_dir.mkdir(parents=True, exist_ok=True)
    cmd = [GROK_BIN, "-p", PROMPT.format(task=task, context=context, hints=hints, skills_dir=skills_dir),
           "--agent", GROK_AGENT, "-m", GROK_MODEL, "--reasoning-effort", GROK_EFFORT,
           "--always-approve", "--no-subagents", "--max-turns", "25", "--output-format", "json",
           "--cwd", str(cwd)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=JOB_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return SkillResult(False, "That task took too long, so I stopped it.")
    try:
        text = json.loads(proc.stdout or "{}").get("text", "").strip()
    except json.JSONDecodeError:
        text = (proc.stdout or "").strip()[-600:]
    if "ANSWER:" in text:  # drop any narration before the spoken answer
        text = text.rsplit("ANSWER:", 1)[1].strip()
    return SkillResult(proc.returncode == 0 and bool(text), text or "Grok didn't come back with an answer.")


def speak(text: str, *, key: str, voice: str) -> None:
    """Say text on the speaker with the same Grok voice (xAI TTS -> afplay)."""
    if os.environ.get("HEYNOX_SILENT") == "1":  # simulated runs never make a sound
        return
    req = urllib.request.Request(
        "https://api.x.ai/v1/tts", method="POST",
        data=json.dumps({"text": text, "voice_id": voice, "language": "en"}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r, tempfile.NamedTemporaryFile(suffix=".mp3") as f:
        f.write(r.read()); f.flush()
        subprocess.run(["afplay", f.name], check=False)


def enqueue(task: str, *, skills_dir: Path, cwd: Path, jobs: Path, log=print) -> str:
    """Queue one background Grok CLI job; returns its id. Returns immediately."""
    job_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
    job = jobs / job_id
    job.mkdir(parents=True, exist_ok=True)
    (job / "task.json").write_text(json.dumps({"id": job_id, "task": task, "skills_dir": str(skills_dir),
                                               "cwd": str(cwd), "queued_at": time.time()}))
    subprocess.Popen([sys.executable, "-m", "heynox.worker", str(job)], cwd=Path(__file__).resolve().parents[1],
                     start_new_session=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log(f"job {job_id} queued: {task[:200]!r}")
    return job_id


async def ask_grok(task: str, library: Library, *, skills_dir: Path, cwd: Path, jobs: Path, log=print) -> SkillResult:
    intent = match_media(task, available=library.skills)
    if intent:
        name, args = intent
        log(f"intent match for {task!r}: {name} {args}")
        return await asyncio.to_thread(library.run, name, args)
    hit = library.confident_match(task)
    if hit:
        log(f"skill cache hit for {task!r}: {hit.name}")
        return await asyncio.to_thread(library.run, hit.name, {})
    enqueue(task, skills_dir=skills_dir, cwd=cwd, jobs=jobs, log=log)
    return SkillResult(True, QUEUED, queued=True)
