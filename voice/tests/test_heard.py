"""Heard-text tracking and the session state machine around barge-in."""

from __future__ import annotations

from cybernet_voice.heard import HeardTextTracker
from cybernet_voice.session import VoiceSession
from cybernet_voice.wake import WakeState


class FakeReporter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None, str | None]] = []

    def report(self, state, *, text=None, heard=None) -> None:
        self.calls.append((state, text, heard))


def make_session() -> tuple[VoiceSession, FakeReporter]:
    reporter = FakeReporter()
    session = VoiceSession(
        session_id="s1",
        client=None,  # type: ignore[arg-type]
        reporter=reporter,  # type: ignore[arg-type]
        wake=WakeState(),
        heard=HeardTextTracker(words_per_sec=2.0),
    )
    return session, reporter


def test_nothing_heard_before_playback() -> None:
    t = HeardTextTracker()
    t.begin()
    t.plan("Gitea is healthy.")
    snap = t.snapshot()
    assert snap.heard == ""
    assert snap.planned == "Gitea is healthy."
    assert not snap.complete


def test_completed_sentences_are_heard() -> None:
    t = HeardTextTracker()
    t.begin()
    for s in ["One.", "Two.", "Three."]:
        t.plan(s)
    t.spoken("One.")
    t.spoken("Two.")
    assert t.snapshot().heard == "One. Two."


def test_partial_sentence_estimate() -> None:
    t = HeardTextTracker(words_per_sec=2.0)
    t.begin()
    t.plan("First sentence.")
    t.plan("Plex has been restarted and is healthy again.")
    t.spoken("First sentence.")
    t.audio_played(1.0)  # ~2 words of the second sentence
    t.audio_played(0.5)  # ~3 words in total
    assert t.snapshot().heard == "First sentence. Plex has been..."


def test_partial_resets_on_next_sentence() -> None:
    t = HeardTextTracker(words_per_sec=2.0)
    t.begin()
    t.plan("A b c.")
    t.plan("D e f.")
    t.audio_played(10)
    t.spoken("A b c.")
    assert t.snapshot().heard == "A b c."
    t.spoken("D e f.")
    snap = t.snapshot()
    assert snap.heard == "A b c. D e f." and snap.complete


def test_begin_clears_previous_reply() -> None:
    t = HeardTextTracker()
    t.begin()
    t.plan("Old.")
    t.spoken("Old.")
    t.begin()
    assert t.snapshot().heard == "" and t.active


def test_session_interruption_reports_heard_text() -> None:
    session, reporter = make_session()
    session.reply_started("status?")
    session.heard.plan("All systems nominal.")
    session.heard.plan("Three Renovate PRs are waiting.")
    session.reply_text_complete()
    session.bot_started_speaking()
    session.heard.spoken("All systems nominal.")
    session.heard.audio_played(1.0)

    snap = session.interrupted(now=100.0)

    assert snap is not None
    assert snap.heard == "All systems nominal. Three Renovate..."
    state, text, heard = reporter.calls[-1]
    assert state == "listening"
    assert heard == "All systems nominal. Three Renovate..."
    assert text == "All systems nominal. Three Renovate PRs are waiting."
    assert not session.bot_active
    assert session.wake.is_awake(105.0)  # follow-up window opened


def test_session_interrupt_when_idle_is_noop() -> None:
    session, reporter = make_session()
    assert session.interrupted(now=1.0) is None
    assert reporter.calls == []


def test_session_reply_lifecycle_states() -> None:
    session, reporter = make_session()
    session.reply_started("hello")
    session.heard.plan("Hello Alice.")
    session.reply_text_complete()
    session.bot_started_speaking()
    session.heard.spoken("Hello Alice.")
    session.bot_stopped_speaking(now=10.0)
    session.reply_finished(now=10.0)
    assert [c[0] for c in reporter.calls] == ["thinking", "speaking", "listening"]
    assert session.wake.is_awake(17.0)
    assert not session.wake.is_awake(19.0)


def test_session_stays_asleep_after_stand_down_confirmation() -> None:
    session, reporter = make_session()
    session.wake.wake(0.0)
    session.reply_started("old")
    session.heard.plan("Old reply.")
    session.interrupted(now=1.0)
    session.stood_down(now=1.5)
    session.wake.extend(2.0)  # the wake processor keeps it awake while the bot talks
    session.bot_started_speaking()  # "Standing down."
    session.bot_stopped_speaking(now=3.0)
    states = [c for c in reporter.calls if c[0] in ("speaking", "idle")]
    assert states[-2:] == [("speaking", None, None), ("idle", None, None)]
    assert not session.wake.is_awake(3.5)
