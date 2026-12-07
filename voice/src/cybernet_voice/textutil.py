"""Small text helpers shared by the stand-down matcher and the ambient filter."""

from __future__ import annotations

import re

_NON_WORD = re.compile(r"[^a-z0-9' ]+")
_SPACES = re.compile(r"\s+")


def normalize(text: str) -> str:
    """Lower-case, drop punctuation, collapse whitespace."""
    text = text.lower().replace("-", " ")
    text = _NON_WORD.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def words(text: str) -> list[str]:
    norm = normalize(text)
    return norm.split(" ") if norm else []


def strip_wake_phrase(text: str, wake_phrases: list[str]) -> str:
    """Remove a leading wake phrase ("Hey Jarvis, what's up" -> "what's up").

    Longer phrases are tried first so "hey jarvis" wins over "jarvis".
    Returns the original text (stripped) if no wake phrase leads it.
    """
    stripped = text.strip()
    phrases = sorted((normalize(p) for p in wake_phrases if p.strip()), key=len, reverse=True)
    for phrase in phrases:
        pattern = r"^\W*" + r"\W+".join(re.escape(w) for w in phrase.split(" ")) + r"\b[\s,.!?:;-]*"
        match = re.match(pattern, stripped, flags=re.I)
        if match:
            return stripped[match.end() :].strip()
    return stripped


def starts_with_wake_phrase(text: str, wake_phrases: list[str]) -> bool:
    return strip_wake_phrase(text, wake_phrases) != text.strip()
