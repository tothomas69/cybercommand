"""Ambient filter, wake gating and turn policy."""

import pytest

from cybernet_voice.ambient import AmbientFilter, TranscriptInfo
from cybernet_voice.config import DEFAULT_IGNORE_PHRASES
from cybernet_voice.policy import DecisionKind, SegmentContext, TurnPolicy, is_echo
from cybernet_voice.speaker_id import SpeakerResult
from cybernet_voice.standdown import StandDownMatcher
from cybernet_voice.textutil import strip_wake_phrase
from cybernet_voice.wake import WakeState

WAKE = ["hey jarvis", "jarvis"]


def make_filter(**kw) -> AmbientFilter:
    return AmbientFilter(ignore_phrases=tuple(DEFAULT_IGNORE_PHRASES), assistant_names=tuple(WAKE), **kw)


def make_policy(state: WakeState, **kw) -> TurnPolicy:
    return TurnPolicy(
        wake_state=state,
        standdown=StandDownMatcher(["stand down"], wake_phrases=WAKE),
        ambient=make_filter(),
        wake_phrases=WAKE,
        **kw,
    )


# --- ambient filter ---------------------------------------------------------


def test_ambient_accepts_request_after_wake() -> None:
    assert make_filter().check("restart monitoring", None, fresh_wake=True).accepted


@pytest.mark.parametrize("text", ["um", "Thank you.", "Thanks for watching!", "hmm", ""])
def test_ambient_drops_fillers_and_hallucinations(text: str) -> None:
    assert not make_filter().check(text, None, fresh_wake=True).accepted


def test_ambient_keeps_short_answers() -> None:
    f = make_filter()
    assert f.check("Yes.", None, fresh_wake=False).accepted
    assert f.check("no", None, fresh_wake=False).accepted


def test_ambient_low_confidence_dropped() -> None:
    f = make_filter()
    assert not f.check("restart gitea", TranscriptInfo(avg_logprob=-1.5), fresh_wake=True).accepted
    assert not f.check("restart gitea", TranscriptInfo(no_speech_prob=0.9), fresh_wake=True).accepted
    assert f.check("restart gitea", TranscriptInfo(avg_logprob=-0.3, no_speech_prob=0.1), fresh_wake=True).accepted


def test_ambient_followup_requires_address() -> None:
    f = make_filter()
    assert not f.check("I think dinner is ready", None, fresh_wake=False).accepted
    assert f.check("what about plex", None, fresh_wake=False).accepted
    assert f.check("Can you check the logs", None, fresh_wake=False).accepted
    assert f.check("the logs for gitea?", None, fresh_wake=False).accepted
    assert f.check("I think Jarvis should restart it", None, fresh_wake=False).accepted
    # ...but a fresh wake accepts it
    assert f.check("I think dinner is ready", None, fresh_wake=True).accepted


def test_ambient_min_words() -> None:
    f = make_filter(min_words=2)
    assert not f.check("status", None, fresh_wake=True).accepted
    assert f.check("status please", None, fresh_wake=True).accepted


def test_ambient_disabled_passes_everything() -> None:
    assert make_filter(enabled=False).check("um", None, fresh_wake=False).accepted


def test_strip_wake_phrase() -> None:
    assert strip_wake_phrase("Hey Jarvis, what's the status?", WAKE) == "what's the status?"
    assert strip_wake_phrase("Jarvis. Restart plex", WAKE) == "Restart plex"
    assert strip_wake_phrase("hey, jarvis! hi", WAKE) == "hi"
    assert strip_wake_phrase("Jarvison is a name", WAKE) == "Jarvison is a name"
    assert strip_wake_phrase("what's up", WAKE) == "what's up"


# --- wake state ---------------------------------------------------------------


def test_wake_state_window_and_history() -> None:
    s = WakeState(listen_secs=8, followup_secs=8)
    assert not s.is_awake(0)
    s.wake(10)
    assert s.is_awake(17) and not s.is_awake(19)
    assert s.was_awake_during(12, 14)
    assert not s.was_awake_during(1, 5)  # before the wake word
    assert s.wake_heard_near(9, 12)
    s.extend(30)
    assert s.is_awake(37)
    assert not s.wake_heard_near(30, 32)


def test_wake_state_utterance_before_wake_rejected() -> None:
    s = WakeState()
    s.wake(20)  # wake word said after the earlier chatter finished
    assert not s.was_awake_during(10, 15)


def test_wake_state_poll_expired_once() -> None:
    s = WakeState(listen_secs=2)
    assert not s.poll_expired(0)
    s.wake(1)
    assert not s.poll_expired(2)
    assert s.poll_expired(4)
    assert not s.poll_expired(5)


def test_wake_state_no_expiry_mid_utterance() -> None:
    s = WakeState(listen_secs=2)
    s.wake(0)
    s.on_speech_start(1)
    assert not s.poll_expired(5)
    s.on_speech_stop(5)
    assert s.poll_expired(5.1)


def test_wake_state_sleep_and_always_awake() -> None:
    s = WakeState()
    s.wake(0)
    s.sleep(1)
    assert not s.is_awake(2)
    assert WakeState(always_awake=True).was_awake_during(0, 1)


# --- turn policy ---------------------------------------------------------------


def test_policy_drops_when_asleep() -> None:
    d = make_policy(WakeState()).decide("restart gitea", SegmentContext(1, 2))
    assert d.kind == DecisionKind.DROP


def test_policy_accepts_after_wake_and_strips_phrase_and_redacts() -> None:
    state = WakeState()
    state.wake(1.5)  # heard during the utterance
    d = make_policy(state).decide(
        "Hey Jarvis, my token is ghp_1234567890abcdefghijABCDEFGHIJ123456", SegmentContext(1, 4)
    )
    assert d.kind == DecisionKind.ACCEPT
    assert d.text.startswith("my token is [redacted]")


def test_policy_standdown_from_anyone_even_asleep() -> None:
    reject = SpeakerResult(False, speaker="kid", score=0.1)
    d = make_policy(WakeState()).decide("Stand down!", SegmentContext(1, 2, speaker=reject))
    assert d.kind == DecisionKind.STAND_DOWN
    assert d.phrase == "Stand down!"


def test_policy_standdown_requires_wake_when_configured() -> None:
    d = make_policy(WakeState(), standdown_requires_wake=True).decide("stand down", SegmentContext(1, 2))
    assert d.kind == DecisionKind.DROP


def test_policy_speaker_rejection() -> None:
    state = WakeState()
    state.wake(0)
    d = make_policy(state).decide("restart gitea", SegmentContext(1, 2, speaker=SpeakerResult(False, "kid", 0.1)))
    assert d.kind == DecisionKind.DROP
    ok = make_policy(state).decide("restart gitea", SegmentContext(1, 2, speaker=SpeakerResult(True, "alice", 0.7)))
    assert ok.kind == DecisionKind.ACCEPT


def test_policy_text_wake_fallback() -> None:
    p = make_policy(WakeState(), wake_text_fallback=True)
    d = p.decide("Jarvis, what's the weather", SegmentContext(1, 2))
    assert d.kind == DecisionKind.ACCEPT and d.woke_by_text
    assert d.text == "what's the weather"


def test_policy_barge_in_modes() -> None:
    state = WakeState()
    state.extend(0, 30)  # follow-up window, no fresh wake word
    seg = SegmentContext(5, 7, during_bot_speech=True, echo_reference="Gitea is healthy.")
    assert make_policy(state, barge_in_mode="wake").decide("what about plex", seg).kind == DecisionKind.DROP
    assert make_policy(state, barge_in_mode="vad").decide("what about plex", seg).kind == DecisionKind.ACCEPT
    assert make_policy(state, barge_in_mode="off").decide("what about plex", seg).kind == DecisionKind.DROP
    # stand-down still works over the bot in every mode
    assert make_policy(state, barge_in_mode="off").decide("stand down", seg).kind == DecisionKind.STAND_DOWN


def test_policy_drops_echo_of_own_reply() -> None:
    state = WakeState()
    state.extend(0, 30)
    seg = SegmentContext(
        5, 7, during_bot_speech=True, echo_reference="Three Renovate pull requests are waiting for you."
    )
    d = make_policy(state, barge_in_mode="vad").decide("Renovate pull requests are waiting", seg)
    assert d.kind == DecisionKind.DROP and "echo" in d.reason


def test_is_echo() -> None:
    assert is_echo("all systems nominal today", "All systems nominal today, Alice.")
    assert not is_echo("restart plex now please", "All systems nominal today, Alice.")
    assert not is_echo("yes", "yes")  # too short to judge


def test_policy_answers_a_bare_wake_word() -> None:
    state = WakeState()
    state.wake(1.5)
    d = make_policy(state).decide("Hey Jarvis!", SegmentContext(1, 2))
    assert d.kind == DecisionKind.WAKE_ONLY


def test_policy_bare_wake_word_over_the_reply_is_not_answered() -> None:
    state = WakeState()
    state.wake(1.5)
    d = make_policy(state).decide("Hey Jarvis", SegmentContext(1, 2, during_bot_speech=True))
    assert d.kind != DecisionKind.WAKE_ONLY


def test_request_after_yes_counts_as_addressed() -> None:
    state = WakeState()
    state.wake(1.0)
    policy = make_policy(state)
    assert policy.decide("Hey Jarvis", SegmentContext(0.5, 1.2)).kind == DecisionKind.WAKE_ONLY
    state.prompted(1.5)
    # 5 s later, no wake word and no question mark: still the request.
    d = policy.decide("Let's play the weather outside.", SegmentContext(6.0, 7.5))
    assert d.kind == DecisionKind.ACCEPT
    # Only the first utterance gets that pass.
    state.extend(8.0)
    d = policy.decide("Let's play the weather outside.", SegmentContext(9.0, 10.5))
    assert d.kind == DecisionKind.DROP
