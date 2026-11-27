"""Deterministic media intents, so play requests don't wait on the Grok CLI.

"Play some country music" / "play some country and western" / "put on some drum and bass"
map to music_play (Apple Music) with the search phrase. "Stop / pause the music" maps to
music_pause, "next song" to music_next, "resume the music" to music_resume. Only an explicit
video request ("play the ... video on YouTube", "watch ...") goes to youtube_play. When the
music skills are missing, play / stop fall back to youtube_play / youtube_stop.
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
    r"r\s*and\s*b|rnb|drum\s*(?:and|n)\s*bass|dnb|house|trance|dance)\b"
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


FALLBACK = {"music_play": "youtube_play", "music_pause": "youtube_stop"}
VIDEO = re.compile(r"\b(?:video|videos|watch)\b")


def match_media(text: str, available=None) -> tuple[str, dict] | None:
    """Return (skill_name, args) for a play/pause/skip request, or None.

    `available` (skill names) picks the YouTube skills when the music ones are missing.
    """
    t = normalize(text)
    if not t:
        return None
    intent = _match(t)
    if intent and available is not None and intent[0] not in available:
        alt = FALLBACK.get(intent[0])
        if not alt or alt not in available:
            return None
        intent = (alt, intent[1])
    return intent


def _match(t: str) -> tuple[str, dict] | None:
    if re.search(r"\b(?:next|skip)\b", t) and re.search(r"\b(?:song|track|tune|one|this)\b", t) \
            and not re.match(r"(?:play|put on)\b", t):
        return ("music_next", {})
    if re.search(r"\b(?:resume|unpause)\b", t) and re.search(r"\b(?:music|song|playing|playback)\b", t):
        return ("music_resume", {})
    if _is_stop(t):
        return ("youtube_stop", {}) if re.search(r"\b(?:youtube|video)\b", t) else ("music_pause", {})
    query = _play_query(t)
    if query:
        if VIDEO.search(t):
            return ("youtube_play", {"query": query})
        return ("music_play", {"query": query})
    return None


def _is_stop(t: str) -> bool:
    if not re.search(r"\b(?:stop|pause|shut\s+off|turn\s+off)\b", t):
        return False
    return bool(re.search(r"\b(?:youtube|video|music|songs?|playlist|radio|playing|tunes?)\b", t))


def _play_query(t: str) -> str | None:
    m = PLAY_PREFIX.match(t)
    if not m:
        return None
    raw = m.group(1).strip()
    had_youtube = bool(re.search(r"\bon\s+(?:youtube|apple\s+music)\b", raw))
    q = re.sub(r"\s+(?:on|in|from)\s+(?:youtube|apple\s+music|the\s+music\s+app)\s*$", "", raw)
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
