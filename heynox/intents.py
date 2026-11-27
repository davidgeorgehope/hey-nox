"""Deterministic media intents, so genre play requests don't wait on the Grok CLI.

"Play some country music" / "play some country and western" / "put on some jazz"
map to youtube_play with the search phrase. "Stop the music" maps to youtube_stop.
Non-media "play" ("play a game", "play with the kids") is left alone.
"""
from __future__ import annotations

import re

WAKE = re.compile(
    r"^(?:(?:hey|hay|hi|hello|okay|ok|they|eh)\s+)"
    r"(?:knox|nox|knocks|nocks|knocked|noxe?s?|dogs|docks|docs|fox|socks|sox|"
    r"rocks|locks|box|knots|nots|knacks?)\s*[,.]?\s+",
    re.I,
)
NOT_MEDIA = re.compile(
    r"\b(?:games?|outside|with|date|ball|catch|house|role|along|fair|dough)\b"
)
MEDIA_WORD = re.compile(
    r"\b(?:music|songs?|album|albums|playlist|radio|track|video|youtube|"
    r"jazz|blues|rock|country|western|classical|classic\s+rock|hip\s*hop|rap|"
    r"pop|metal|folk|soul|reggae|techno|edm|disco|punk|indie|gospel|bluegrass|"
    r"r\s*and\s*b|rnb)\b"
)
PLAY_PREFIX = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+(?:please\s+)?)?"
    r"(?:play|put\s+on|listen\s+to)\s+(.+)$"
)
GENERIC = re.compile(r"^(?:it|that|this|something|anything)$")


def normalize(text: str) -> str:
    t = re.sub(r"\byou\s+tube\b", "youtube", text.lower().strip())
    t = re.sub(r"[?!]+", "", t)
    t = WAKE.sub("", t)
    t = re.sub(r"^(?:please\s+)+", "", t)
    return re.sub(r"\s+", " ", t).strip(" .,")


def match_media(text: str) -> tuple[str, dict] | None:
    """Return (skill_name, args) for a play/stop request, or None."""
    t = normalize(text)
    if not t:
        return None
    if _is_stop(t):
        return ("youtube_stop", {})
    query = _play_query(t)
    if query:
        return ("youtube_play", {"query": query})
    return None


def _is_stop(t: str) -> bool:
    if not re.search(r"\b(?:stop|pause|shut\s+off|turn\s+off)\b", t):
        return False
    return bool(re.search(r"\b(?:youtube|video|music|songs?|playlist|radio|playing)\b", t))


def _play_query(t: str) -> str | None:
    m = PLAY_PREFIX.match(t)
    if not m:
        return None
    raw = m.group(1).strip()
    had_youtube = bool(re.search(r"\bon\s+youtube\b", raw))
    q = re.sub(r"\s+on\s+youtube\s*$", "", raw)
    q = re.sub(r"\s+(?:please|for\s+me)\s*$", "", q).strip(" .,")
    has_some = bool(re.match(r"some\s+", q))
    q = re.sub(r"^some\s+", "", q)
    if not q or GENERIC.match(q) or NOT_MEDIA.search(q):
        return None
    if has_some or had_youtube or MEDIA_WORD.search(q):
        return q
    words = q.split()
    if 1 <= len(words) <= 6:
        return q
    return None
