"""The Vosk model the wake listener needs: find it, migrate it, fetch it if missing.

The model used to live in ~/.cache/hey-nox, and a cache cleanup deleted it on
2026-12-06, which left the wake process crash-looping (Nox deaf) for hours. So it
now lives in ~/.local/share/hey-nox; an old ~/.cache copy is moved over, and a
missing or incomplete model is downloaded again (to a temp dir, extracted, checked,
then renamed into place, so a half-finished fetch is never mistaken for a model).

A startup failure is written to outcomes.jsonl as a voice_error at most once an hour
(record_outage), so tools/outcomes-report.sh shows the outage.
"""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Callable

from . import outcomes

NAME = "vosk-model-small-en-us-0.15"
URL = f"https://alphacephei.com/vosk/models/{NAME}.zip"
DEFAULT_DIR = Path.home() / ".local/share/hey-nox" / NAME
LEGACY_DIR = Path.home() / ".cache/hey-nox" / NAME
REQUIRED = ("am/final.mdl", "conf/model.conf", "conf/mfcc.conf", "graph")
OUTAGE_STAMP = Path(os.environ.get("HEYNOX_WAKE_OUTAGE_STAMP",
                                   Path.home() / ".local/state/hey-nox/wake-outage.stamp"))
OUTAGE_EVERY_S = float(os.environ.get("HEYNOX_WAKE_OUTAGE_EVERY_S", "3600"))


class ModelError(RuntimeError):
    pass


def missing(d: Path) -> list[str]:
    """What a usable model dir lacks (empty list: complete)."""
    out = []
    for rel in REQUIRED:
        p = d / rel
        if not p.exists() or (p.is_dir() and not any(p.iterdir())) or (p.is_file() and p.stat().st_size == 0):
            out.append(rel)
    return out


def download(url: str, dest: Path) -> None:
    with urllib.request.urlopen(url, timeout=60) as r, dest.open("wb") as f:
        shutil.copyfileobj(r, f)


def fetch(dest: Path, url: str = URL, downloader: Callable[[str, Path], None] = download,
          log: Callable[[str], None] = print) -> Path:
    """Download and unpack the model into dest atomically (temp dir in the same parent, then rename)."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    log(f"model: fetching {url} -> {dest}")
    with tempfile.TemporaryDirectory(prefix=".fetch-", dir=dest.parent) as tmp:
        z = Path(tmp) / "m.zip"
        downloader(url, z)
        with zipfile.ZipFile(z) as zf:
            zf.extractall(tmp)
        z.unlink()
        tops = [p for p in Path(tmp).iterdir() if p.is_dir()]
        src = Path(tmp) / dest.name if (Path(tmp) / dest.name).is_dir() else (tops[0] if len(tops) == 1 else Path(tmp))
        if lack := missing(src):
            raise ModelError(f"downloaded model from {url} is incomplete (missing {', '.join(lack)})")
        if dest.exists():  # an incomplete leftover: move it aside first so the rename is atomic
            old = Path(tmp) / ".old"
            dest.rename(old)
        src.rename(dest)
    log(f"model: ready at {dest}")
    return dest


def ensure(env: str | None = None, default: Path | None = None, legacy: Path | None = None,
           fetcher: Callable[[Path], Path] | None = None, log: Callable[[str], None] = print) -> Path:
    """Return a complete model dir, migrating from ~/.cache or fetching it if needed; raise ModelError otherwise.

    HEYNOX_VOSK_MODEL (env) pins a dir: it is used as-is and never fetched or moved."""
    env = os.environ.get("HEYNOX_VOSK_MODEL") if env is None else env
    default = default or DEFAULT_DIR
    legacy = legacy or LEGACY_DIR
    if env:
        d = Path(env)
        if lack := missing(d):
            raise ModelError(f"HEYNOX_VOSK_MODEL={d} is not a usable Vosk model (missing {', '.join(lack)})")
        return d
    if not missing(default):
        return default
    if legacy != default and legacy.is_dir() and not missing(legacy):
        log(f"model: moving {legacy} -> {default}")
        default.parent.mkdir(parents=True, exist_ok=True)
        if default.exists():
            shutil.rmtree(default)
        shutil.move(str(legacy), str(default))
        return default
    log(f"model: {default} is missing or incomplete ({', '.join(missing(default))}); fetching it again")
    try:
        d = (fetcher or (lambda p: fetch(p, log=log)))(default)
    except ModelError:
        raise
    except Exception as exc:
        raise ModelError(f"could not fetch the Vosk model into {default}: {exc!r}") from exc
    if lack := missing(d):
        raise ModelError(f"fetched model at {d} is incomplete (missing {', '.join(lack)})")
    return d


def record_outage(reason: str, error: str, now: float | None = None, stamp: Path | None = None,
                  path: Path | None = None, every_s: float | None = None) -> bool:
    """Write one voice_error line per outage per hour (the wake process restarts every few seconds)."""
    now = time.time() if now is None else now
    stamp = stamp or OUTAGE_STAMP
    every_s = OUTAGE_EVERY_S if every_s is None else every_s
    try:
        last = float(stamp.read_text().strip() or 0)
    except (OSError, ValueError):
        last = float("-inf")
    if now - last < every_s:
        return False
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text(str(now))
    outcomes.append({"kind": "voice_error", "request": None, "reason": reason,
                     "error": f"wake: {reason}: {error}"[:500]}, path)
    return True


def clear_outage(stamp: Path | None = None) -> bool:
    """The listener is up again: forget the outage so the next one is recorded at once."""
    stamp = stamp or OUTAGE_STAMP
    try:
        stamp.unlink()
        return True
    except FileNotFoundError:
        return False
