"""Script library: one-line-described executables the voice model can run directly.

A skill is any executable file whose first lines carry a header:

    # nox-skill: pool_status
    # description: Say whether the pool pump is on or off.
    # args: hours:int Number of hours to run (optional)
    # side-effects: yes
    # verify-after: 60

Arguments arrive as JSON on stdin and as NOX_ARG_<NAME> env vars. Whatever the
script prints on stdout is the result Nox speaks. A line starting with
"NOX_AFTER_SPEECH:" is stripped from the result and run once Nox stops talking
(for example to start music after the spoken confirmation).

Every run is checked (see heynox.outcomes): by default a run passes when it exits 0 with a
non-empty result inside its timeout. A skill whose effect can quietly fail later (music
that stops after an ad, a lock the appliance ignored) adds "verify-after: N": N seconds
after the run, the same executable runs again with NOX_VERIFY=1, the original NOX_ARG_*
and NOX_RESULT (what the run printed), and prints "ok: <why>" or "fail: <why>".
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

HEADER_RE = re.compile(r"^#\s*(nox-skill|description|args?|side-effects|verify-after)\s*:\s*(.*)$", re.I)
ARG_RE = re.compile(r"^(\w+)(?::(\w+))?\s*(.*)$")
TOKEN_RE = re.compile(r"[a-z0-9]+")
STOP = frozenset("a an the to of in for and or is it me my please can you what whats do does".split())
AFTER_PREFIX = "NOX_AFTER_SPEECH:"


@dataclass(frozen=True)
class Arg:
    name: str
    type: str  # "string" | "integer" | "number" | "boolean"
    help: str
    optional: bool


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    args: tuple[Arg, ...] = ()
    side_effects: bool = True
    verify_after: float | None = None  # seconds; None = only the default check

    def signature(self) -> str:
        if not self.args:
            return self.name
        parts = [f"{a.name}{'?' if a.optional else ''}:{a.type}" for a in self.args]
        return f"{self.name}({', '.join(parts)})"


@dataclass
class SkillResult:
    ok: bool
    text: str
    after_speech: list[str] = field(default_factory=list)
    queued: bool = False  # work continues in the background; the answer is announced later
    ran: tuple[str, dict] | None = None  # (skill, args) when a tool ran a skill on the model's behalf


_TYPES = {"int": "integer", "integer": "integer", "float": "number", "number": "number",
          "bool": "boolean", "boolean": "boolean", "str": "string", "string": "string"}


def parse_skill(path: Path) -> Skill | None:
    try:
        head = path.read_text(errors="replace").splitlines()[:25]
    except OSError:
        return None
    fields: dict[str, list[str]] = {}
    for line in head:
        m = HEADER_RE.match(line.strip())
        if m:
            fields.setdefault(m.group(1).lower().rstrip("s").replace("arg", "args"), []).append(m.group(2).strip())
    name = (fields.get("nox-skill") or [""])[0]
    desc = (fields.get("description") or [""])[0]
    if not name or not desc:
        return None
    args: list[Arg] = []
    for spec in fields.get("args", []):
        if not spec or spec.lower() == "none":
            continue
        m = ARG_RE.match(spec)
        if m:
            help_ = m.group(3).strip()
            args.append(Arg(m.group(1), _TYPES.get((m.group(2) or "string").lower(), "string"),
                            help_, "optional" in help_.lower()))
    side = (fields.get("side-effect") or ["yes"])[0].lower() not in {"no", "false", "none"}
    try:
        after = float((fields.get("verify-after") or [""])[0].split()[0])
    except (ValueError, IndexError):
        after = None
    return Skill(name, desc, path, tuple(args), side, after)


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN_RE.findall(text.lower()) if t not in STOP]


class Library:
    """Skills from several dirs (later dirs win on name clash) with BM25 search."""

    def __init__(self, dirs: list[Path]):
        found: dict[str, Skill] = {}
        for d in dirs:
            if not d.is_dir():
                continue
            for p in sorted(d.iterdir()):
                if p.is_file() and os.access(p, os.X_OK):
                    s = parse_skill(p)
                    if s:
                        found[s.name] = s
        self.skills = found
        self._docs = {n: tokens(f"{s.name.replace('_', ' ')} {s.description}") for n, s in found.items()}
        n = max(len(self._docs), 1)
        self._avgdl = sum(len(d) for d in self._docs.values()) / n if self._docs else 1.0
        df: dict[str, int] = {}
        for d in self._docs.values():
            for t in set(d):
                df[t] = df.get(t, 0) + 1
        self._idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}

    def catalog(self) -> str:
        lines = []
        for s in self.skills.values():
            lines.append(f"- {s.signature()}: {s.description}")
            lines += [f"    {a.name}: {a.help}" for a in s.args if a.help]
        return "\n".join(lines)

    def search(self, query: str, k: int = 3) -> list[tuple[float, Skill]]:
        q = tokens(query)
        scored = []
        for name, doc in self._docs.items():
            score = 0.0
            for t in q:
                f = doc.count(t)
                if f:
                    score += self._idf.get(t, 0) * f * 2.2 / (f + 1.2 * (0.25 + 0.75 * len(doc) / self._avgdl))
            if score > 0:
                scored.append((score, self.skills[name]))
        scored.sort(key=lambda x: -x[0])
        return scored[:k]

    def confident_match(self, query: str, *, min_score: float = 1.0, margin: float = 1.5) -> Skill | None:
        """A no-arg skill that clearly wins the search, safe to run without asking the model."""
        hits = self.search(query, k=2)
        if not hits:
            return None
        top, skill = hits[0]
        runner_up = hits[1][0] if len(hits) > 1 else 0.0
        if skill.args and any(not a.optional for a in skill.args):
            return None
        if top >= min_score and top >= margin * max(runner_up, 1e-9):
            return skill
        return None

    def verify(self, name: str, args: dict, result_text: str, *, timeout: float = 60) -> tuple[bool, str]:
        """Run a skill's verify-after hook now: (ok, reason)."""
        skill = self.skills.get(name)
        if not skill:
            return False, f"no skill named {name}"
        env = dict(os.environ, NOX_VERIFY="1", NOX_RESULT=result_text)
        for k, v in (args or {}).items():
            env[f"NOX_ARG_{k.upper()}"] = v if isinstance(v, str) else json.dumps(v)
        try:
            proc = subprocess.run([str(skill.path)], input=json.dumps(args or {}), capture_output=True,
                                  text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return False, f"verify timed out after {timeout:.0f}s"
        out = (proc.stdout or "").strip().splitlines()
        line = out[-1] if out else (proc.stderr or "").strip()[-200:]
        ok = proc.returncode == 0 and not line.lower().startswith("fail")
        return ok, re.sub(r"^(?:ok|fail)\s*:\s*", "", line, flags=re.I) or f"exit {proc.returncode}"

    def run(self, name: str, args: dict | None = None, *, timeout: float = 60) -> SkillResult:
        skill = self.skills.get(name)
        if not skill:
            return SkillResult(False, f"No skill named {name}.")
        args = args or {}
        missing = [a.name for a in skill.args if not a.optional and a.name not in args]
        if missing:
            return SkillResult(False, f"{name} needs: {', '.join(missing)}.")
        env = dict(os.environ)
        for k, v in args.items():
            env[f"NOX_ARG_{k.upper()}"] = v if isinstance(v, str) else json.dumps(v)
        try:
            proc = subprocess.run([str(skill.path)], input=json.dumps(args), capture_output=True,
                                  text=True, timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return SkillResult(False, f"{name} timed out after {timeout:.0f}s.")
        lines = (proc.stdout or "").strip().splitlines()
        after = [ln[len(AFTER_PREFIX):].strip() for ln in lines if ln.startswith(AFTER_PREFIX)]
        text = "\n".join(ln for ln in lines if not ln.startswith(AFTER_PREFIX)).strip()
        if proc.returncode != 0:
            err = (proc.stderr or "").strip()[-300:]
            return SkillResult(False, text or err or f"{name} failed (exit {proc.returncode}).", after, ran=(name, args))
        return SkillResult(True, text or "Done.", after, ran=(name, args))
