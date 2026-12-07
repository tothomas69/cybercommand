"""Barge-in heard-text tracking.

The TTS service emits a ``TTSTextFrame`` for each sentence *after* that
sentence's audio, and the output transport only lets it through once the
preceding audio has been written. A processor placed after the output
transport therefore sees each sentence roughly when the listener finished
hearing it. Audio frames for the next sentence that have been played give a
rough estimate of how far into that sentence the listener got.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class HeardSnapshot:
    planned: str
    heard: str
    complete: bool


@dataclass
class HeardTextTracker:
    words_per_sec: float = 2.6
    _planned: list[str] = field(default_factory=list)
    _spoken_count: int = 0
    _spoken_extra: list[str] = field(default_factory=list)
    _partial_secs: float = 0.0
    _active: bool = False

    @property
    def active(self) -> bool:
        return self._active

    def begin(self) -> None:
        self._planned.clear()
        self._spoken_extra.clear()
        self._spoken_count = 0
        self._partial_secs = 0.0
        self._active = True

    def plan(self, sentence: str) -> None:
        """A sentence was handed to TTS."""
        if sentence.strip():
            self._planned.append(sentence.strip())

    def spoken(self, text: str) -> None:
        """A TTSTextFrame passed the output transport: that sentence was played."""
        text = text.strip()
        if not text:
            return
        if self._spoken_count < len(self._planned):
            self._spoken_count += 1
        else:
            # Text we did not plan (e.g. a spoken confirmation); keep it anyway.
            self._spoken_extra.append(text)
        self._partial_secs = 0.0

    def audio_played(self, secs: float) -> None:
        """Bot audio for the sentence currently playing was written out."""
        self._partial_secs += secs

    def end(self) -> None:
        self._active = False

    def snapshot(self) -> HeardSnapshot:
        heard_parts = self._planned[: self._spoken_count] + self._spoken_extra
        partial = self._partial_sentence()
        if partial:
            heard_parts.append(partial)
        planned = " ".join(self._planned)
        complete = self._spoken_count >= len(self._planned) and not partial
        return HeardSnapshot(planned=planned, heard=" ".join(heard_parts).strip(), complete=complete)

    def _partial_sentence(self) -> str:
        if self._spoken_count >= len(self._planned) or self._partial_secs <= 0:
            return ""
        sentence_words = self._planned[self._spoken_count].split()
        n = int(self._partial_secs * self.words_per_sec)
        n = min(n, len(sentence_words))
        if n <= 0:
            return ""
        suffix = "" if n == len(sentence_words) else "..."
        return " ".join(sentence_words[:n]) + suffix
