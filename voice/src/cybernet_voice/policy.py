"""Turn policy: decide what to do with one finished transcript.

Order matters and is the safety contract:

1. Stand-down phrases win over everything, from any speaker (speaker ID is
   bypassed) and, by default, even while asleep.
2. Otherwise the assistant must have been awake while the words were spoken.
3. Speaker ID (if enabled) must accept the voice.
4. The ambient filter must accept the text.
5. Secrets are redacted before the text leaves the service.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from cybernet_voice.ambient import AmbientFilter, TranscriptInfo
from cybernet_voice.redact import redact_secrets
from cybernet_voice.speaker_id import SpeakerResult
from cybernet_voice.standdown import StandDownMatcher
from cybernet_voice.textutil import starts_with_wake_phrase, strip_wake_phrase, words
from cybernet_voice.wake import WakeState


class DecisionKind(StrEnum):
    STAND_DOWN = "stand_down"
    DROP = "drop"
    ACCEPT = "accept"
    # Only the wake word was said ("Hey Jarvis", then a pause): answer, keep listening.
    WAKE_ONLY = "wake_only"


@dataclass(frozen=True)
class SegmentContext:
    """What the STT stage knows about the audio behind a transcript."""

    start: float
    end: float
    info: TranscriptInfo | None = None
    speaker: SpeakerResult | None = None  # None: speaker ID not run
    during_bot_speech: bool = False  # the bot was speaking/thinking when this began
    echo_reference: str = ""  # the reply text being spoken, for echo detection


@dataclass(frozen=True)
class TurnDecision:
    kind: DecisionKind
    text: str = ""
    reason: str = ""
    phrase: str = ""
    woke_by_text: bool = False


class TurnPolicy:
    def __init__(
        self,
        *,
        wake_state: WakeState,
        standdown: StandDownMatcher,
        ambient: AmbientFilter,
        wake_phrases: list[str],
        wake_text_fallback: bool = False,
        standdown_requires_wake: bool = False,
        barge_in_mode: str = "wake",
        echo_overlap: float = 0.8,
    ) -> None:
        self.wake_state = wake_state
        self._standdown = standdown
        self._ambient = ambient
        self._wake_phrases = wake_phrases
        self._wake_text_fallback = wake_text_fallback
        self._standdown_requires_wake = standdown_requires_wake
        self._barge_in_mode = barge_in_mode
        self._echo_overlap = echo_overlap

    def decide(self, text: str, seg: SegmentContext) -> TurnDecision:
        raw = text.strip()
        if not raw:
            return TurnDecision(DecisionKind.DROP, reason="empty transcript")

        awake = self.wake_state.was_awake_during(seg.start, seg.end)
        fresh = self.wake_state.wake_heard_near(seg.start, seg.end)
        if awake and not fresh:
            fresh = self.wake_state.take_prompt(seg.start)
        text_wake = self._wake_text_fallback and starts_with_wake_phrase(raw, self._wake_phrases)

        match = self._standdown.match(raw)
        if match and (awake or text_wake or not self._standdown_requires_wake):
            heard = redact_secrets(raw)
            return TurnDecision(DecisionKind.STAND_DOWN, text=heard, phrase=heard, reason=match.phrase)

        if not (awake or text_wake):
            return TurnDecision(DecisionKind.DROP, reason="asleep (no wake word)")

        if seg.speaker is not None and not seg.speaker.accepted:
            return TurnDecision(DecisionKind.DROP, reason=f"speaker not accepted ({seg.speaker.describe()})")

        if seg.during_bot_speech:
            if self._barge_in_mode == "off":
                return TurnDecision(DecisionKind.DROP, reason="spoke over the reply (barge-in off)")
            if self._barge_in_mode == "wake" and not (fresh or text_wake):
                return TurnDecision(DecisionKind.DROP, reason="spoke over the reply without the wake word")
            if is_echo(raw, seg.echo_reference, self._echo_overlap):
                return TurnDecision(DecisionKind.DROP, reason="echo of the assistant's own reply")

        body = strip_wake_phrase(raw, self._wake_phrases)
        if not body.strip(" ,.!?") and (fresh or text_wake) and not seg.during_bot_speech:
            return TurnDecision(DecisionKind.WAKE_ONLY, reason="wake word only")
        verdict = self._ambient.check(body, seg.info, fresh_wake=fresh or text_wake)
        if not verdict.accepted:
            return TurnDecision(DecisionKind.DROP, reason=f"ambient filter: {verdict.reason}")

        return TurnDecision(DecisionKind.ACCEPT, text=redact_secrets(body), woke_by_text=text_wake and not awake)


def is_echo(transcript: str, reference: str, overlap: float = 0.8, min_words: int = 3) -> bool:
    """True if most of the transcript's words appear in what the bot is saying.

    A cheap guard against the assistant hearing itself through the TV when
    acoustic echo cancellation lets some of its voice through.
    """
    heard = words(transcript)
    if len(heard) < min_words or not reference:
        return False
    ref = set(words(reference))
    return sum(1 for w in heard if w in ref) / len(heard) >= overlap
