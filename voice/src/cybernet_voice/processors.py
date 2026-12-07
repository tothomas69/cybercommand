"""Custom Pipecat frame processors for the Cybernet voice pipeline.

transport.input()
  -> VADProcessor (Silero)
  -> WakeWordProcessor        openWakeWord on raw audio, wake window, barge-in
  -> CybernetWhisperSTTService
  -> ConversationGate         stand-down, wake gate, speaker ID, ambient filter, redaction
  -> OrchestratorLLMProcessor the "LLM stage": streams the Chief's reply
  -> TTS (Kokoro blend)
  -> transport.output()
  -> HeardTextProcessor       sees what was actually played
"""

from __future__ import annotations

import dataclasses
import time

from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import (
    AggregatedTextFrame,
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    Frame,
    InputAudioRawFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    TTSTextFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.utils.text.base_text_aggregator import TextType

from cybernet_voice.config import Settings
from cybernet_voice.policy import DecisionKind, SegmentContext, TurnPolicy
from cybernet_voice.sentences import SentenceSplitter, clean_for_speech
from cybernet_voice.session import VoiceSession
from cybernet_voice.wake import OWW_SAMPLE_RATE, WakeWordDetector


def _peak(audio: bytes) -> int:
    import numpy as np

    samples = np.frombuffer(audio, dtype=np.int16)
    return int(np.abs(samples.astype(np.int32)).max()) if samples.size else 0


class WakeWordProcessor(FrameProcessor):
    """Runs openWakeWord on incoming audio and owns the wake window timing."""

    def __init__(
        self,
        *,
        session: VoiceSession,
        detector: WakeWordDetector | None,
        barge_in_mode: str,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self._session = session
        self._detector = detector
        self._barge_in_mode = barge_in_mode
        self._resampler = create_stream_resampler()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        now = time.monotonic()
        session = self._session

        if isinstance(frame, InputAudioRawFrame):
            session.meter.add(now, _peak(frame.audio))
            if self._detector is not None and await self._detect(frame):
                logger.info(f"Wake word {self._detector.last_label!r} detected (score {self._detector.last_score:.2f})")
                bot_was_active = session.bot_active
                session.woke(now)
                if bot_was_active and self._barge_in_mode in ("wake", "vad"):
                    await self._interrupt(now)
            if session.bot_active:
                session.wake.extend(now)  # stay awake for the whole reply
            elif session.wake.poll_expired(now):
                session.fell_asleep()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            session.wake.on_speech_start(now)
            if self._barge_in_mode == "vad" and session.bot_active and session.wake.is_awake(now):
                await self._interrupt(now)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            session.wake.on_speech_stop(now)
        elif isinstance(frame, BotStartedSpeakingFrame) and direction == FrameDirection.UPSTREAM:
            session.bot_started_speaking()
        elif isinstance(frame, BotStoppedSpeakingFrame) and direction == FrameDirection.UPSTREAM:
            session.bot_stopped_speaking(now)

        await self.push_frame(frame, direction)

    async def _detect(self, frame: InputAudioRawFrame) -> bool:
        assert self._detector is not None
        audio = frame.audio
        if frame.sample_rate != OWW_SAMPLE_RATE:
            audio = await self._resampler.resample(audio, frame.sample_rate, OWW_SAMPLE_RATE)
        if frame.num_channels > 1:
            import numpy as np

            samples = np.frombuffer(audio, dtype=np.int16).reshape(-1, frame.num_channels)
            audio = samples.mean(axis=1).astype(np.int16).tobytes()
        return self._detector.process(audio)

    async def _interrupt(self, now: float) -> None:
        snapshot = self._session.interrupted(now)
        if snapshot is not None:
            logger.info(f"Barge-in; user heard: {snapshot.heard!r}")
        await self.broadcast_interruption()


class ConversationGate(FrameProcessor):
    """Turns finished transcripts into stand-down calls, drops, or user turns."""

    def __init__(self, *, session: VoiceSession, policy: TurnPolicy, settings: Settings, **kwargs) -> None:
        super().__init__(**kwargs)
        self._session = session
        self._policy = policy
        self._cfg = settings

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
            await self._handle_transcript(frame)
            return
        await self.push_frame(frame, direction)

    async def _handle_transcript(self, frame: TranscriptionFrame) -> None:
        now = time.monotonic()
        session = self._session
        seg = frame.result if isinstance(frame.result, SegmentContext) else SegmentContext(now, now)
        if seg.during_bot_speech:
            seg = dataclasses.replace(seg, echo_reference=session.heard.snapshot().planned)

        decision = self._policy.decide(frame.text, seg)

        if decision.kind == DecisionKind.STAND_DOWN:
            logger.warning(f"Stand-down phrase heard: {decision.phrase!r}")
            if session.bot_active:
                session.interrupted(now)
                await self.broadcast_interruption()
            # Own task: an interruption must never cancel the kill switch call.
            self.create_task(self._stand_down(decision.phrase), name="stand-down")
            return

        if decision.kind == DecisionKind.WAKE_ONLY:
            # Without a reply here a pause after the wake word just times out in silence.
            session.woke(now)
            logger.info(f"Wake word only ({frame.text!r}); answering {self._cfg.wake_reply!r}")
            if self._cfg.wake_reply and not session.bot_active:
                session.wake.prompted(now)
                await self.push_frame(TTSSpeakFrame(self._cfg.wake_reply))
            return

        if decision.kind == DecisionKind.DROP:
            logger.info(f"Ignored {frame.text!r}: {decision.reason}")
            return

        if decision.woke_by_text:
            session.woke(now)
        if session.bot_active:
            session.interrupted(now)
            await self.broadcast_interruption()
        session.wake.extend(now)
        logger.info(f"User turn: {decision.text!r}")
        await self.push_frame(TranscriptionFrame(decision.text, frame.user_id, frame.timestamp, frame.language))

    async def _stand_down(self, phrase: str) -> None:
        ok = await self._session.client.stand_down(phrase)
        self._session.stood_down(time.monotonic())
        reply = self._cfg.standdown_confirmation if ok else self._cfg.standdown_failure_reply
        await self.push_frame(TTSSpeakFrame(reply))


class OrchestratorLLMProcessor(FrameProcessor):
    """The pipeline's "LLM stage": forwards the user turn to the orchestrator's
    Chief and streams the reply into TTS one sentence at a time.

    Runs inside the processor's frame task, so a barge-in (InterruptionFrame)
    cancels the in-flight HTTP stream automatically.
    """

    def __init__(self, *, session: VoiceSession, settings: Settings, **kwargs) -> None:
        super().__init__(**kwargs)
        self._session = session
        self._cfg = settings

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TranscriptionFrame) and direction == FrameDirection.DOWNSTREAM:
            await self._respond(frame.text)
            return
        await self.push_frame(frame, direction)

    async def _respond(self, text: str) -> None:
        session = self._session
        session.reply_started(text)
        await self.push_frame(LLMFullResponseStartFrame())
        splitter = SentenceSplitter()
        spoke = False
        streamed = False
        error: str | None = None

        async for event in session.client.converse(text, session.session_id):
            if event.kind == "delta":
                streamed = True
                for sentence in splitter.feed(event.text):
                    spoke |= await self._speak(sentence)
            elif event.kind == "done":
                if not streamed and event.text:
                    for sentence in splitter.feed(event.text + "\n"):
                        spoke |= await self._speak(sentence)
                break
            else:
                error = event.text
                break

        for sentence in splitter.flush():
            spoke |= await self._speak(sentence)
        if error:
            logger.error(f"Orchestrator converse error: {error}")
            if not spoke:
                await self._speak(self._cfg.orchestrator_error_reply)

        session.reply_text_complete()
        await self.push_frame(LLMFullResponseEndFrame())

    async def _speak(self, sentence: str) -> bool:
        text = clean_for_speech(sentence)
        if not text:
            return False
        self._session.heard.plan(text)
        await self.push_frame(AggregatedTextFrame(text, TextType.SENTENCE))
        return True


class HeardTextProcessor(FrameProcessor):
    """Placed after transport.output(): records what has actually been played."""

    def __init__(self, *, session: VoiceSession, **kwargs) -> None:
        super().__init__(**kwargs)
        self._session = session

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            heard = self._session.heard
            if isinstance(frame, TTSTextFrame):
                heard.spoken(frame.text)
            elif isinstance(frame, TTSAudioRawFrame) and frame.sample_rate:
                heard.audio_played(len(frame.audio) / (2 * frame.sample_rate * max(frame.num_channels, 1)))
            elif isinstance(frame, LLMFullResponseEndFrame) and heard.active:
                self._session.reply_finished(time.monotonic())
        await self.push_frame(frame, direction)
