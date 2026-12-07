"""Detect spoken stand-down (kill switch) commands.

Matching is deliberately forgiving: stand-down is the safe direction, so a
false positive costs a re-arm from the HUD, while a miss could leave agents
running. It still requires the phrase to make up most of the utterance, so a
long sentence that merely contains "stand down" does not trip it.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher

from cybernet_voice.textutil import normalize, strip_wake_phrase


@dataclass(frozen=True)
class StandDownMatch:
    phrase: str
    score: float


class StandDownMatcher:
    def __init__(
        self,
        phrases: list[str],
        *,
        fuzzy_threshold: float = 0.82,
        max_extra_words: int = 4,
        wake_phrases: list[str] | None = None,
    ) -> None:
        self._phrases = [normalize(p) for p in phrases if normalize(p)]
        self._threshold = fuzzy_threshold
        self._max_extra = max_extra_words
        self._wake_phrases = wake_phrases or []

    def match(self, text: str) -> StandDownMatch | None:
        utterance = normalize(strip_wake_phrase(text, self._wake_phrases))
        if not utterance:
            return None
        tokens = utterance.split(" ")
        best: StandDownMatch | None = None
        for phrase in self._phrases:
            p_tokens = phrase.split(" ")
            if len(tokens) > len(p_tokens) + self._max_extra:
                continue
            score = self._best_window_score(tokens, p_tokens)
            if score >= self._threshold and (best is None or score > best.score):
                best = StandDownMatch(phrase=phrase, score=score)
        return best

    @staticmethod
    def _best_window_score(tokens: list[str], p_tokens: list[str]) -> float:
        """Best similarity between the phrase and any window of the utterance.

        Windows of the phrase length +/- 1 token are compared with spaces
        removed, so "standown" and "stand dawn" both score highly against
        "stand down".
        """
        target = "".join(p_tokens)
        best = 0.0
        n = len(p_tokens)
        for size in {max(1, n - 1), n, n + 1}:
            for start in range(0, max(1, len(tokens) - size + 1)):
                window = "".join(tokens[start : start + size])
                if not window:
                    continue
                if window == target:
                    return 1.0
                best = max(best, SequenceMatcher(None, window, target).ratio())
        return best
