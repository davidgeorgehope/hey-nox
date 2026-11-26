"""Fuzzy 'hey Nox' matching on streaming speech-to-text output.

Local recognisers spell the name many ways ("hey knocks", "they knox", "okay nocks").
A hit needs a greeting word before the name anywhere in the text, or the name as the
very first word of an utterance ("Nox, what's the weather").
"""
from __future__ import annotations

import re

NAME = r"(?:knox|nox|knocks|nocks|knocked|noxe?s?)"
GREET = r"(?:hey|hay|hi|hello|okay|ok|they|a|eh)"
ANYWHERE = re.compile(rf"\b{GREET}\s+{NAME}\b")
AT_START = re.compile(rf"^(?:the\s+)?{NAME}\b(?!['\u2019]s)")


def is_wake(text: str) -> bool:
    t = text.lower().strip()
    return bool(t) and bool(ANYWHERE.search(t) or AT_START.match(t))
