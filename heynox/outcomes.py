"""Outcome log: did each request to Nox actually work?

One JSON object per line in $HEYNOX_OUTCOMES (default ~/.local/state/hey-nox/outcomes.jsonl).
Only conversations that really started are written (a verified wake, a handoff, or an
announcement), so ordinary chatter the wake listener hears never lands here.

Kinds of line ("kind"):
  tool     every tool dispatch: request id, tool, skill + args, ok, result, duration_s, and
           the default check (exit 0, non-empty result, inside the timeout)
  check    a skill's verify-after hook, N seconds later (e.g. music still playing?)
  request  one per conversation when it ends: vosk, transcript, wake_verified, heard,
           replies, tools, end reason, outcome "ok" / "fail" and the reasons
  repeat   the same thing asked again (or "no, I said...") within 30 s of the last
           conversation ending: a strong sign that one failed
  voice_error  a Grok Voice API error or a fatal session error
  job      a queued ask_grok job finished (or failed)

`python -m heynox.outcomes report [--since "2026-11-27 13:00"]` (tools/outcomes-report.sh)
prints the failures.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

PATH = Path(os.environ.get("HEYNOX_OUTCOMES", Path.home() / ".local/state/hey-nox/outcomes.jsonl"))
REPEAT_S = float(os.environ.get("HEYNOX_REPEAT_S", "30"))
CORRECTION = re.compile(r"^(?:no+|nope|not that|that's not|that is not|wrong|i said|i asked|stop that)\b"
                        r"|\b(?:i said|i asked for|not what i asked|wrong (?:song|one|thing))\b", re.I)
WORD = re.compile(r"[a-z0-9]+")
WAKE_WORDS = {"hey", "nox", "knox", "ok", "okay", "please", "can", "you", "could", "the", "a", "some"}


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def append(rec: dict, path: Path | None = None) -> dict:
    path = path or PATH
    rec = {"ts": now_iso(), **rec}
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:  # one short write per line: appends from several processes stay whole
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    return rec


def read(path: Path | None = None) -> list[dict]:
    path = path or PATH
    if not path.exists():
        return []
    out = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def words(text: str) -> set[str]:
    return {w for w in WORD.findall((text or "").lower()) if w not in WAKE_WORDS}


def similar(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def default_check(ok: bool, text: str, duration_s: float, timeout_s: float = 60) -> tuple[bool, str]:
    if not ok:
        return False, "the tool reported failure"
    if not (text or "").strip():
        return False, "empty result"
    if duration_s > timeout_s:
        return False, f"took {duration_s:.0f}s (over {timeout_s:.0f}s)"
    return True, "exit 0 with a result"


class Recorder:
    """Collects one conversation's outcome; every dispatch is written as it happens."""

    def __init__(self, mode: str, *, skill_dirs: list[Path] | None = None, path: Path | None = None,
                 spawn_checks: bool = True):
        self.id = uuid.uuid4().hex[:10]
        self.mode = mode  # "wake" | "handoff" | "announce" | "simulate"
        self.path = path or PATH
        self.skill_dirs = skill_dirs or []
        self.spawn_checks = spawn_checks
        self.started = time.time()
        self.vosk: str | None = None
        self.transcript: str | None = None
        self.wake_verified = False
        self.heard: list[str] = []
        self.replies: list[str] = []
        self.tools: list[dict] = []
        self.errors: list[str] = []
        self.finished = False

    # --- events -----------------------------------------------------------------------
    def wake(self, transcript: str, vosk: str | None = None) -> None:
        self.transcript, self.vosk, self.wake_verified = transcript, vosk, True
        self._check_repeat(transcript)

    def heard_text(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        if self.transcript is None:  # handoff sessions: the first thing heard is the request
            self.transcript = text
            self._check_repeat(text)
        else:
            self.heard.append(text)

    def reply(self, text: str) -> None:
        if (text or "").strip():
            self.replies.append(text.strip())

    def error(self, err) -> None:
        msg = err if isinstance(err, str) else json.dumps(err, default=str)
        self.errors.append(msg[:500])
        append({"kind": "voice_error", "request": self.id, "error": msg[:500]}, self.path)

    def tool(self, tool: str, args: dict, *, ok: bool, text: str, duration_s: float,
             skill: str | None = None, skill_args: dict | None = None, queued: bool = False,
             verify_after: float | None = None) -> dict:
        check_ok, why = default_check(ok, text, duration_s)
        rec = {"kind": "tool", "request": self.id, "tool": tool, "args": args, "skill": skill,
               "skill_args": skill_args, "ok": ok, "queued": queued, "result": (text or "")[:400],
               "duration_s": round(duration_s, 2), "check": {"ok": check_ok, "reason": why}}
        if verify_after and check_ok and skill:
            rec["verify_after_s"] = verify_after
        rec = append(rec, self.path)
        self.tools.append(rec)
        if rec.get("verify_after_s") and self.spawn_checks:
            self._spawn_check(rec)
        return rec

    def finish(self, end_reason: str) -> dict | None:
        if self.finished:
            return None
        self.finished = True
        if self.mode in ("wake", "handoff") and not self.wake_verified and self.transcript is None:
            return None  # not addressed to Nox (or nothing heard): keep chatter out of the log
        reasons = []
        if self.errors:
            reasons.append(f"voice error: {self.errors[0][:120]}")
        if self.wake_verified and not self.tools and not self.replies:
            reasons.append("silence: verified wake but no tool and no spoken answer")
        for t in self.tools:
            if not t["check"]["ok"]:
                reasons.append(f"{t.get('skill') or t['tool']}: {t['check']['reason']}")
        if end_reason in ("socket closed", "max length"):
            reasons.append(f"session ended: {end_reason}")
        return append({"kind": "request", "request": self.id, "mode": self.mode, "vosk": self.vosk,
                       "transcript": self.transcript, "wake_verified": self.wake_verified,
                       "heard": self.heard, "replies": self.replies,
                       "tools": [{"tool": t["tool"], "skill": t.get("skill"), "ok": t["check"]["ok"]} for t in self.tools],
                       "end": end_reason, "duration_s": round(time.time() - self.started, 1),
                       "outcome": "fail" if reasons else "ok", "reasons": reasons}, self.path)

    # --- helpers ----------------------------------------------------------------------
    def _check_repeat(self, text: str) -> None:
        prev = next((r for r in reversed(read(self.path)) if r.get("kind") == "request"), None)
        if not prev or not prev.get("transcript"):
            return
        try:
            ended = dt.datetime.fromisoformat(prev["ts"]).timestamp()
        except (KeyError, ValueError):
            return
        gap = time.time() - ended
        if gap > REPEAT_S:
            return
        sim = similar(text, prev["transcript"])
        if sim >= 0.5 or CORRECTION.search(re.sub(r"^\W*(?:hey\s+\w+\W+)?", "", text.lower())):
            append({"kind": "repeat", "request": self.id, "of": prev["request"], "gap_s": round(gap, 1),
                    "similarity": round(sim, 2), "transcript": text, "previous": prev["transcript"],
                    "reason": "asked again" if sim >= 0.5 else "correction"}, self.path)

    def _spawn_check(self, rec: dict) -> None:
        job = {"request": self.id, "tool_ts": rec["ts"], "skill": rec["skill"], "args": rec.get("skill_args") or {},
               "result": rec["result"], "after_s": rec["verify_after_s"], "dirs": [str(d) for d in self.skill_dirs],
               "path": str(self.path)}
        subprocess.Popen([sys.executable, "-m", "heynox.outcomes", "check", json.dumps(job)],
                         cwd=str(Path(__file__).resolve().parents[1]), start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def run_check(job: dict, *, sleep=time.sleep) -> dict:
    """The delayed verify-after check (runs detached, so it outlives the conversation)."""
    from .skills import Library
    path = Path(job["path"])
    sleep(max(0.0, float(job["after_s"])))
    # A later tool call (pause, a different song...) supersedes this one: not a failure.
    later = [r for r in read(path) if r.get("kind") == "tool" and r.get("ts", "") > job["tool_ts"]]
    if later:
        ok, why = True, f"superseded by {later[0].get('skill') or later[0].get('tool')} before the check"
    else:
        ok, why = Library([Path(d) for d in job["dirs"]]).verify(job["skill"], job["args"], job["result"])
    return append({"kind": "check", "request": job["request"], "skill": job["skill"], "args": job["args"],
                   "after_s": job["after_s"], "ok": ok, "reason": why}, path)


def failures(records: list[dict], since: str | None = None) -> list[dict]:
    out = []
    for r in records:
        if since and r.get("ts", "") < since:
            continue
        k = r.get("kind")
        if (k == "request" and r.get("outcome") == "fail") or k in ("voice_error", "repeat") \
                or (k in ("check", "job") and not r.get("ok")) or (k == "tool" and not r.get("check", {}).get("ok", True)):
            out.append(r)
    return out


def describe(r: dict) -> str:
    k, ts = r.get("kind"), r.get("ts", "")
    if k == "request":
        return f"{ts} request {r['request']} FAIL {r.get('transcript')!r}: {'; '.join(r.get('reasons', []))}"
    if k == "tool":
        return f"{ts} tool {r['request']} {r.get('skill') or r['tool']} {json.dumps(r.get('skill_args') or r.get('args'))}: {r['check']['reason']} ({r.get('result', '')[:120]!r})"
    if k == "check":
        return f"{ts} check {r['request']} {r['skill']} {json.dumps(r.get('args'))} after {r.get('after_s')}s: {r.get('reason')}"
    if k == "repeat":
        return f"{ts} repeat {r['request']} -> previous {r['of']} {r.get('previous')!r} ({r.get('reason')}, {r.get('gap_s')}s later): {r.get('transcript')!r}"
    if k == "voice_error":
        return f"{ts} voice_error {r.get('request')}: {(r.get('reason') + ': ' if r.get('reason') else '') + r.get('error', '')[:200]}"
    if k == "job":
        return f"{ts} job {r.get('job')} failed: {r.get('task', '')[:100]!r} {r.get('result', '')[:120]!r}"
    return json.dumps(r)


def normalize_since(since: str | None) -> str | None:
    """'2026-11-27 13:00', '2026-11-27', '13:00' (today) or '2h' / '30m' ago -> ISO with offset."""
    if not since:
        return None
    m = re.fullmatch(r"(\d+)\s*([mhd])", since.strip())
    if m:
        secs = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
        return dt.datetime.fromtimestamp(time.time() - secs).astimezone().isoformat(timespec="seconds")
    s = since.strip()
    if re.fullmatch(r"\d{1,2}:\d{2}", s):
        s = f"{dt.date.today()} {s}"
    return dt.datetime.fromisoformat(s).astimezone().isoformat(timespec="seconds")


def main() -> int:
    ap = argparse.ArgumentParser(description="hey-nox outcome log")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check")
    c.add_argument("job")
    r = sub.add_parser("report")
    r.add_argument("--since", help="'2026-11-27 13:00', '13:00', or '2h' ago")
    r.add_argument("--all", action="store_true", help="every request, not only failures")
    a = ap.parse_args()
    if a.cmd == "check":
        run_check(json.loads(a.job))
        return 0
    since = normalize_since(a.since)
    recs = read()
    if a.all:
        for x in recs:
            if x.get("kind") == "request" and (not since or x["ts"] >= since):
                print(f"{x['ts']} {x['outcome'].upper():4} {x.get('transcript')!r} -> "
                      f"{', '.join(t.get('skill') or t['tool'] for t in x.get('tools', [])) or 'no tool'}")
    fails = failures(recs, since)
    for x in fails:
        print(describe(x))
    total = sum(1 for x in recs if x.get("kind") == "request" and (not since or x["ts"] >= since))
    print(f"{len(fails)} failure line(s), {total} request(s){' since ' + since if since else ''}. Log: {PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
