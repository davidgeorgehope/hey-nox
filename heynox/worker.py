"""Background Grok CLI job: runs one queued request and leaves the answer in the outbox.

Started detached by fallback.enqueue. At most HEYNOX_JOB_SLOTS jobs run at once;
the rest wait their turn here. The wake listener picks the outbox file up and
speaks it, so this process never touches the speaker or the microphone.
"""
from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import time
from pathlib import Path

from . import outcomes, voice
from .fallback import run_grok
from .skills import Library, SkillResult

SLOTS = int(os.environ.get("HEYNOX_JOB_SLOTS", "3"))


def take_slot(jobs: Path):
    """Block until one of SLOTS run-slots is free; returns the held lock file."""
    jobs.mkdir(parents=True, exist_ok=True)
    while True:
        for i in range(SLOTS):
            f = open(jobs / f"slot-{i}.lock", "w")
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return f
            except OSError:
                f.close()
        time.sleep(0.5)


def main(job: Path) -> None:
    spec = json.loads((job / "task.json").read_text())
    job_id, task = spec["id"], spec["task"]
    slot = take_slot(job.parent)
    t0 = time.time()
    voice.log(f"job {job_id} started (waited {t0 - spec['queued_at']:.1f}s in queue): {task[:200]!r}")
    try:
        library = Library([voice.REPO / "skills", Path(spec["skills_dir"])])
        res = run_grok(task, library, skills_dir=Path(spec["skills_dir"]), cwd=Path(spec["cwd"]))
    except Exception as exc:  # noqa: BLE001 - always report back
        res = SkillResult(False, f"That job failed: {exc}")
    duration = time.time() - t0
    voice.log(f"job {job_id} done in {duration:.1f}s ok={res.ok}: {res.text[:300]!r}")
    try:
        outcomes.append({"kind": "job", "job": job_id, "request": spec.get("request_id"), "task": task[:300],
                         "ok": res.ok, "result": res.text[:400], "duration_s": round(duration, 1)})
    except OSError:
        pass
    voice.OUTBOX.mkdir(parents=True, exist_ok=True)
    tmp = voice.OUTBOX / f"{job_id}.tmp"
    tmp.write_text(json.dumps({"id": job_id, "request": task, "ok": res.ok, "text": res.text,
                               "duration_s": round(duration, 1), "done_at": time.time()}))
    tmp.rename(voice.OUTBOX / f"{job_id}.json")  # the listener only looks at *.json
    shutil.rmtree(job, ignore_errors=True)
    slot.close()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
