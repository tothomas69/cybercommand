"""Ambient filter: drop transcripts that are noise or not meant for the assistant.

Runs after the wake gate. Two strictness levels:

* fresh wake (the wake word was heard in or just before this utterance):
  accept almost anything with real words in it;
* follow-up window (awake because a reply just finished): additionally
  require the utterance to look addressed to the assistant, since the room
  may simply have carried on talking.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from cybernet_voice.textutil import normalize, words

_REQUEST_STARTERS = {
    # questions
    "what",
    "whats",
    "what's",
    "when",
    "where",
    "which",
    "who",
    "whos",
    "who's",
    "why",
    "how",
    "hows",
    "how's",
    "is",
    "are",
    "was",
    "were",
    "do",
    "does",
    "did",
    "can",
    "could",
    "would",
    "will",
    "should",
    "shall",
    "may",
    "have",
    "has",
    "any",
    # imperatives commonly used with a homelab assistant
    "show",
    "tell",
    "give",
    "list",
    "check",
    "restart",
    "redeploy",
    "merge",
    "open",
    "close",
    "start",
    "stop",
    "run",
    "find",
    "read",
    "send",
    "set",
    "turn",
    "put",
    "pull",
    "bring",
    "dismiss",
    "hide",
    "explain",
    "summarise",
    "summarize",
    "remind",
    "repeat",
    "say",
    "status",
    "approve",
    "cancel",
    "ignore",
    "skip",
    "continue",
    "go",
    # polite / continuation markers
    "please",
    "and",
    "also",
    "then",
    "ok",
    "okay",
    "right",
    "so",
    "actually",
    "now",
    "next",
    # short answers to a question from the assistant
    "yes",
    "yeah",
    "yep",
    "no",
    "nope",
    "sure",
    "affirmative",
    "negative",
    "correct",
}
_ADDRESS_WORDS = {"you", "your", "you're", "youre"}


@dataclass(frozen=True)
class TranscriptInfo:
    """Confidence data attached to a transcript by the STT stage."""

    avg_logprob: float | None = None
    no_speech_prob: float | None = None


@dataclass(frozen=True)
class AmbientVerdict:
    accepted: bool
    reason: str = ""


@dataclass
class AmbientFilter:
    enabled: bool = True
    min_words: int = 1
    followup_min_words: int = 1
    min_avg_logprob: float = -1.0
    max_no_speech_prob: float = 0.6
    followup_require_address: bool = True
    ignore_phrases: tuple[str, ...] = ()
    assistant_names: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        self._ignore = {normalize(p) for p in self.ignore_phrases if normalize(p)}
        self._names = {normalize(n) for n in self.assistant_names if normalize(n)}

    def check(self, text: str, info: TranscriptInfo | None, *, fresh_wake: bool) -> AmbientVerdict:
        """``text`` should already have any leading wake phrase removed."""
        if not self.enabled:
            return AmbientVerdict(bool(text.strip()), "" if text.strip() else "empty")

        tokens = words(text)
        if not tokens:
            return AmbientVerdict(False, "empty")

        minimum = self.min_words if fresh_wake else self.followup_min_words
        if len(tokens) < minimum:
            return AmbientVerdict(False, f"too short ({len(tokens)} < {minimum} words)")

        if normalize(text) in self._ignore:
            return AmbientVerdict(False, "filler or known hallucination")

        if info is not None:
            if info.avg_logprob is not None and info.avg_logprob < self.min_avg_logprob:
                return AmbientVerdict(False, f"low confidence (avg_logprob {info.avg_logprob:.2f})")
            if info.no_speech_prob is not None and info.no_speech_prob > self.max_no_speech_prob:
                return AmbientVerdict(False, f"likely not speech (no_speech_prob {info.no_speech_prob:.2f})")

        if not fresh_wake and self.followup_require_address and not self.looks_addressed(text):
            return AmbientVerdict(False, "follow-up does not look addressed to the assistant")

        return AmbientVerdict(True)

    def looks_addressed(self, text: str) -> bool:
        tokens = words(text)
        if not tokens:
            return False
        if text.rstrip().endswith("?"):
            return True
        if tokens[0] in _REQUEST_STARTERS:
            return True
        if any(t in _ADDRESS_WORDS for t in tokens):
            return True
        norm = " " + normalize(text) + " "
        if any(f" {name} " in norm for name in self._names):
            return True
        # "what about gitea" / "how about the logs"
        return bool(re.match(r"^(what|how) about\b", normalize(text)))
