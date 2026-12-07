"""Incremental sentence splitting for sentence-streamed TTS.

The orchestrator streams reply text as small deltas. ``SentenceSplitter``
buffers them and releases each sentence as soon as it is complete, so the
first sentence can be spoken while the rest of the reply is still arriving.
"""

from __future__ import annotations

import re

_TERMINATORS = ".!?…"
_CLOSERS = "\"')]}’”"

# Lower-cased tokens (without the trailing period) that end in "." but do not
# end a sentence.
_ABBREVIATIONS = {
    "mr",
    "mrs",
    "ms",
    "dr",
    "prof",
    "sr",
    "jr",
    "st",
    "vs",
    "etc",
    "e.g",
    "i.e",
    "approx",
    "no",
    "fig",
    "inc",
    "ltd",
    "co",
    "dept",
    "est",
    "min",
    "max",
}

# Split long run-on text at a clause boundary once it gets this long.
MAX_SENTENCE_CHARS = 240


def _is_abbreviation(buffer: str, dot_index: int) -> bool:
    """True if the '.' at ``dot_index`` belongs to an abbreviation or initial."""
    start = dot_index
    while start > 0 and not buffer[start - 1].isspace():
        start -= 1
    token = buffer[start:dot_index].lower().lstrip("(\"'")
    if not token:
        return False
    if token in _ABBREVIATIONS:
        return True
    # Single initials such as "J. R. R. Tolkien".
    return len(token) == 1 and token.isalpha()


class SentenceSplitter:
    """Feed text deltas in, get complete sentences out."""

    def __init__(self, max_chars: int = MAX_SENTENCE_CHARS) -> None:
        self._buffer = ""
        self._max_chars = max_chars

    def feed(self, delta: str) -> list[str]:
        self._buffer += delta
        out: list[str] = []
        while True:
            sentence = self._take_sentence()
            if sentence is None:
                break
            if sentence:
                out.append(sentence)
        return out

    def flush(self) -> list[str]:
        rest = self._buffer.strip()
        self._buffer = ""
        return [rest] if rest else []

    def reset(self) -> None:
        self._buffer = ""

    def _take_sentence(self) -> str | None:
        buf = self._buffer
        # A blank line or newline always ends a unit (lists, paragraphs).
        newline = buf.find("\n")
        boundary = self._find_terminator(buf)
        if newline != -1 and (boundary is None or newline < boundary):
            boundary = newline + 1
        if boundary is None and len(buf) > self._max_chars:
            boundary = self._find_clause_break(buf)
        if boundary is None:
            return None
        sentence, self._buffer = buf[:boundary].strip(), buf[boundary:].lstrip()
        return sentence

    def _find_terminator(self, buf: str) -> int | None:
        """Index just past a confirmed sentence end, or None.

        A terminator is confirmed only when followed by whitespace, so we
        never split "3.5" or a URL, and never emit before we know the next
        delta does not continue the token.
        """
        for i, ch in enumerate(buf):
            if ch not in _TERMINATORS:
                continue
            end = i + 1
            while end < len(buf) and (buf[end] in _TERMINATORS or buf[end] in _CLOSERS):
                end += 1
            if end >= len(buf):
                return None  # need lookahead
            if not buf[end].isspace():
                continue
            if ch == "." and _is_abbreviation(buf, i):
                continue
            return end
        return None

    def _find_clause_break(self, buf: str) -> int:
        window = buf[: self._max_chars]
        for sep in ("; ", ": ", ", ", " "):
            idx = window.rfind(sep)
            if idx > self._max_chars // 3:
                return idx + len(sep)
        return self._max_chars


_MD_LINK = re.compile(r"\[([^\]]+)\]\((?:[^)]+)\)")
_URL = re.compile(r"https?://\S+")
_CODE_FENCE = re.compile(r"```.*?```", re.S)
_INLINE_MARKUP = re.compile(r"[*_`#>|~]+")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+", re.M)
_SPACES = re.compile(r"\s+")


def clean_for_speech(text: str) -> str:
    """Remove markdown and other things a TTS engine would read out badly."""
    text = _CODE_FENCE.sub(" ", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _URL.sub("a link", text)
    text = _BULLET.sub("", text)
    text = _INLINE_MARKUP.sub("", text)
    return _SPACES.sub(" ", text).strip()
