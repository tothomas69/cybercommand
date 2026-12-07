"""Frame-level tests of the custom Pipecat processors (no audio, no models).

Uses pipecat's own ``run_test`` harness from pipecat-ai 1.15.0.
"""

from __future__ import annotations

import json

import httpx
from pipecat.frames.frames import (
    AggregatedTextFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TranscriptionFrame,
    TTSSpeakFrame,
    TTSTextFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from cybernet_voice.config import Settings
from cybernet_voice.heard import HeardTextTracker
from cybernet_voice.orchestrator_client import OrchestratorClient, StateReporter
from cybernet_voice.pipeline import build_policy
from cybernet_voice.policy import SegmentContext
from cybernet_voice.processors import ConversationGate, HeardTextProcessor, OrchestratorLLMProcessor
from cybernet_voice.session import VoiceSession
from cybernet_voice.wake import WakeState


def sse(*events: dict) -> bytes:
    return "".join(f"data: {json.dumps(e)}\n\n" for e in events).encode()


class Recorder:
    def __init__(self, sse_body: bytes = b"") -> None:
        self.requests: list[tuple[str, dict]] = []
        self.sse_body = sse_body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.url.path, json.loads(request.content or b"{}")))
        if request.url.path == "/api/chief/converse":
            return httpx.Response(200, content=self.sse_body, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"ok": True})


def make_session(recorder: Recorder) -> VoiceSession:
    client = OrchestratorClient("http://orch", "tok", transport=httpx.MockTransport(recorder))
    return VoiceSession(
        session_id="voice-test",
        client=client,
        reporter=StateReporter(client, enabled=False),
        wake=WakeState(),
        heard=HeardTextTracker(),
    )


def transcript(text: str, start: float = 0.0, end: float = 1.0, **kw) -> TranscriptionFrame:
    return TranscriptionFrame(text, "", "2026-10-31T00:00:00Z", result=SegmentContext(start, end, **kw))


async def test_llm_stage_streams_sentences_from_orchestrator() -> None:
    rec = Recorder(
        sse(
            {"delta": "All systems nominal. Three"},
            {"delta": " PRs are pending."},
            {"done": True, "reply": "All systems nominal. Three PRs are pending."},
        )
    )
    session = make_session(rec)
    down, _ = await run_test(
        OrchestratorLLMProcessor(session=session, settings=Settings(_env_file=None)),
        frames_to_send=[TranscriptionFrame("status?", "", "now")],
        expected_down_frames=[
            LLMFullResponseStartFrame,
            AggregatedTextFrame,
            AggregatedTextFrame,
            LLMFullResponseEndFrame,
        ],
    )
    assert [f.text for f in down if isinstance(f, AggregatedTextFrame)] == [
        "All systems nominal.",
        "Three PRs are pending.",
    ]
    assert rec.requests[0] == (
        "/api/chief/converse",
        {"text": "status?", "session_id": "voice-test", "source": "voice"},
    )
    assert session.heard.snapshot().planned == "All systems nominal. Three PRs are pending."


async def test_llm_stage_speaks_error_reply_when_orchestrator_fails() -> None:
    rec = Recorder(sse({"error": "spend cap"}))
    settings = Settings(_env_file=None)
    down, _ = await run_test(
        OrchestratorLLMProcessor(session=make_session(rec), settings=settings),
        frames_to_send=[TranscriptionFrame("status?", "", "now")],
        expected_down_frames=[LLMFullResponseStartFrame, AggregatedTextFrame, LLMFullResponseEndFrame],
    )
    assert down[1].text == settings.orchestrator_error_reply


async def test_gate_forwards_addressed_turn_with_wake_phrase_stripped() -> None:
    rec = Recorder()
    session = make_session(rec)
    session.wake.wake(0.5)
    settings = Settings(_env_file=None)
    down, _ = await run_test(
        ConversationGate(session=session, policy=build_policy(settings, session.wake), settings=settings),
        frames_to_send=[transcript("Hey Jarvis, restart monitoring.", 0.0, 2.0)],
        expected_down_frames=[TranscriptionFrame],
    )
    assert down[0].text == "restart monitoring."
    assert rec.requests == []


async def test_gate_drops_when_asleep() -> None:
    session = make_session(Recorder())
    settings = Settings(_env_file=None)
    await run_test(
        ConversationGate(session=session, policy=build_policy(settings, session.wake), settings=settings),
        frames_to_send=[transcript("restart monitoring", 0.0, 2.0)],
        expected_down_frames=[],
    )


async def test_gate_stand_down_calls_killswitch_and_confirms() -> None:
    rec = Recorder()
    session = make_session(rec)
    settings = Settings(_env_file=None)
    down, _ = await run_test(
        ConversationGate(session=session, policy=build_policy(settings, session.wake), settings=settings),
        frames_to_send=[transcript("Stand down!"), SleepFrame(sleep=0.3)],
        expected_down_frames=[TTSSpeakFrame],
    )
    assert rec.requests == [("/api/killswitch/stand-down", {"source": "voice", "phrase": "Stand down!"})]
    assert down[0].text == settings.standdown_confirmation


async def test_gate_barge_in_interrupts_active_reply() -> None:
    session = make_session(Recorder())
    session.wake.wake(0.5)
    session.reply_started("old question")
    session.heard.plan("A long answer that is still playing.")
    settings = Settings(_env_file=None, barge_in_mode="vad")
    down, up = await run_test(
        ConversationGate(session=session, policy=build_policy(settings, session.wake), settings=settings),
        frames_to_send=[transcript("Jarvis, what about plex", 0.0, 2.0, during_bot_speech=True)],
        expected_down_frames=[InterruptionFrame, TranscriptionFrame],
    )
    assert down[1].text == "what about plex"
    assert not session.bot_active


async def test_heard_processor_tracks_played_text_and_finishes_reply() -> None:
    session = make_session(Recorder())
    session.reply_started("q")
    session.heard.plan("One.")
    session.heard.plan("Two.")
    await run_test(
        HeardTextProcessor(session=session),
        frames_to_send=[TTSTextFrame("One.", text_type="sentence"), LLMFullResponseEndFrame()],
    )
    assert not session.heard.active
    assert session.heard.snapshot().heard == "One."
    assert session.wake.is_awake(session.wake._intervals[-1].end - 1)
