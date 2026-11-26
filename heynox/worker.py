"""Detached Grok CLI job for one ask_grok call; announces late answers itself."""
from __future__ import annotations

import json
import shutil
import sys
import time
from pathlib import Path

from . import voice
from .fallback import run_grok, speak
from .skills import Library


def main(job: Path) -> None:
    spec = json.loads((job / "task.json").read_text())
    library = Library([voice.REPO / "skills", Path(spec["skills_dir"])])
    t0 = time.time()
    res = run_grok(spec["task"], library, skills_dir=Path(spec["skills_dir"]), cwd=Path(spec["cwd"]))
    tmp = job / "result.tmp"
    tmp.write_text(json.dumps({"ok": res.ok, "text": res.text}))
    tmp.rename(job / "result.json")
    voice.log(f"grok job done in {time.time() - t0:.1f}s ok={res.ok}: {res.text[:300]!r}")
    for _ in range(40):  # the session either takes the answer or hands it back to us
        if (job / "consumed").exists():
            break
        if (job / "announce").exists():
            voice.log("announcing late grok answer")
            speak(res.text, key=voice.load_key(), voice=voice.VOICE)
            break
        time.sleep(0.1)
    shutil.rmtree(job, ignore_errors=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
