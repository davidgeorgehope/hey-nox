"""Fallback for anything no skill covers: hand the task to the Grok CLI agent.

Order: a confident skill match (BM25, no-arg skill) runs directly. Otherwise a
detached worker runs Grok CLI with the closest skills as hints and asks it to
save a parameterized skill when the job is likely to recur. If the worker takes
longer than the voice session wants to wait, it announces the answer on the
speaker itself when it's done, so the conversation never hangs.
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
from pathlib import Path

from .skills import Library, SkillResult

GROK_BIN = os.environ.get("HEYNOX_GROK_BIN", str(Path.home() / ".grok/bin/grok"))
GROK_MODEL = os.environ.get("HEYNOX_GROK_MODEL", "grok-4.7")
GROK_EFFORT = os.environ.get("HEYNOX_GROK_EFFORT", "low")
GROK_AGENT = os.environ.get("HEYNOX_GROK_AGENT", "grok")
GROK_CONTEXT = os.environ.get("HEYNOX_GROK_CONTEXT", "")
WAIT_S = float(os.environ.get("HEYNOX_GROK_WAIT_S", "25"))
JOB_TIMEOUT_S = float(os.environ.get("HEYNOX_GROK_TIMEOUT_S", "600"))
HANDOFF = ("Still working on it. The answer will be announced on the speaker when it's ready. "
           "Tell the user that in a few words and end the conversation.")

PROMPT = """You are the hands of Nox, a home voice assistant on this Mac. Do this task for the user, then reply with one or two short plain spoken sentences (no markdown, no lists) giving the result.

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


async def ask_grok(task: str, library: Library, *, skills_dir: Path, cwd: Path, log=print) -> SkillResult:
    hit = library.confident_match(task)
    if hit:
        log(f"skill cache hit for {task!r}: {hit.name}")
        return await asyncio.to_thread(library.run, hit.name, {})
    job = Path(tempfile.mkdtemp(prefix="hey-nox-job-"))
    (job / "task.json").write_text(json.dumps({"task": task, "skills_dir": str(skills_dir), "cwd": str(cwd)}))
    subprocess.Popen([sys.executable, "-m", "heynox.worker", str(job)], cwd=Path(__file__).resolve().parents[1],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + WAIT_S
    result = job / "result.json"
    while time.time() < deadline:
        if result.exists():
            (job / "consumed").touch()
            r = json.loads(result.read_text())
            return SkillResult(r["ok"], r["text"])
        await asyncio.sleep(0.25)
    (job / "announce").touch()
    log(f"ask_grok still running after {WAIT_S:.0f}s; worker will announce ({job})")
    return SkillResult(True, HANDOFF)
