"""Fuzzy 'hey Nox' matching on streaming speech-to-text output.

Local recognisers spell the name many ways ("hey knocks", "they knox", "okay nocks").
A hit needs a greeting word before the name anywhere in the text, or the name as the
very first word of an utterance ("Nox, what's the weather").

Vosk also often hears "Nox" as a nearby short word ("dogs", "docks", "fox"). Those
only count when a request follows, so "hey dogs" to the pets, or "hey dog what's up",
stay quiet, while "hey dogs play some country and western" starts a conversation.

Those rules run on free-form Vosk text, which often never spells the name at all
("canucks", "hey not"). The main spotter is a second Vosk recogniser restricted to
SPOT_GRAMMAR: forced to choose between "hey knox" and [unk], it says "hey knox" for
every way the phrase was heard so far. Either one is only a candidate; the strong
transcript of the captured clip decides (heard_request).
"""
from __future__ import annotations

import math
import re

NAME = r"(?:knox|nox|knocks|nocks|knocked|noxe?s?)"
GREET = r"(?:hey|hay|hi|hello|okay|ok|they|yeah|a|eh)"  # streaming STT hears "hey" as "yeah"
# Near-misses of "Nox" that are also ordinary words; not enough on their own.
NEAR = r"(?:dogs|docks|docs|fox|socks|sox|rocks|locks|box|knots|nots|knacks?)"
# A following request, maybe with a couple of words in between ("hey dogs can you play").
REQUEST = (
    r"(?:play|put|stop|pause|resume|turn|set|lock|unlock|mute|unmute|volume|"
    r"what's|whats|what|how's|hows|how|tell|check|status|weather|time|"
    r"start|shut|skip|smoker|pump|youtube|music|song|listen)"
)
ANYWHERE = re.compile(rf"\b{GREET}\s+{NAME}\b")
AT_START = re.compile(rf"^(?:the\s+)?{NAME}\b(?!['\u2019]s)")
NEAR_REQUEST = re.compile(rf"\b{GREET}\s+{NEAR}\b[,.]?(?:\s+\w+){{0,3}}\s+{REQUEST}\b")


def is_wake(text: str) -> bool:
    t = text.lower().strip()
    return bool(t) and bool(ANYWHERE.search(t) or AT_START.match(t) or NEAR_REQUEST.search(t))


SPOT_GRAMMAR = '["hey knocks", "hey knox", "[unk]"]'
SPOTTED = re.compile(r"\bhey kno(?:x|cks)\b")


def spotted(grammar_text: str) -> bool:
    """The grammar-restricted recogniser heard the whole phrase (a bare "knox" doesn't count)."""
    return bool(SPOTTED.search(grammar_text))


def heard_request(transcript: str) -> str | None:
    """From a strong transcript: the request after "hey Nox" ("" if only the name), or None if not addressed."""
    t = re.sub(r"[^\w'\s]", " ", transcript.lower()).split()
    t = " ".join(t)
    m = ANYWHERE.search(t) or AT_START.match(t)
    return None if m is None else t[m.end():].strip()


# Chatter before "hey Nox" is not for Nox. Chatter after it that just repeats the chatter
# before it (a TV or someone else carrying on) is not a request either.
ECHO_MIN_WORDS = 3
ONLY_CALLED = "Hey Nox."  # forwarded when nothing was asked: the session replies "Yes?"


def _norm(text: str) -> list[str]:
    return re.sub(r"[^\w'\s]", " ", text.lower()).split()


def _repeats(before: list[str], after: list[str]) -> bool:
    """Most of after (at least ECHO_MIN_WORDS words) appears as a run inside before."""
    if len(after) < ECHO_MIN_WORDS:
        return False
    need = max(ECHO_MIN_WORDS, math.ceil(0.6 * len(after)))
    for n in range(len(after), need - 1, -1):
        run = after[:n]
        if any(before[i:i + n] == run for i in range(len(before) - n + 1)):
            return True
    return False


def addressed(transcript: str) -> str:
    """What to hand the assistant: the transcript from "hey Nox" on, or ONLY_CALLED if no request follows.

    Returns the transcript unchanged if it has no wake phrase (the caller only forwards addressed clips).
    """
    text = " ".join(_norm(transcript))
    m = ANYWHERE.search(text) or AT_START.match(text)
    if m is None:
        return transcript
    words = text.split()
    cut = len(text[:m.start()].split())
    end = len(text[:m.end()].split())
    before, wake, after = words[:cut], words[cut:end], words[end:]
    if not after or _repeats(before, after):
        return ONLY_CALLED
    return " ".join(wake + after)
