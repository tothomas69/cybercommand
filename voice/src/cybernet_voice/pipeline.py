"""Builds and runs one Pipecat pipeline per WebRTC connection."""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass

from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.transports.base_transport import TransportParams
from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
from pipecat.transports.smallwebrtc.transport import SmallWebRTCTransport
from pipecat.workers.runner import WorkerRunner

from cybernet_voice.ambient import AmbientFilter
from cybernet_voice.config import Settings
from cybernet_voice.heard import HeardTextTracker
from cybernet_voice.models import ModelRegistry
from cybernet_voice.orchestrator_client import OrchestratorClient, StateReporter
from cybernet_voice.policy import TurnPolicy
from cybernet_voice.processors import (
    ConversationGate,
    HeardTextProcessor,
    OrchestratorLLMProcessor,
    WakeWordProcessor,
)
from cybernet_voice.session import VoiceSession
from cybernet_voice.standdown import StandDownMatcher
from cybernet_voice.stt import CybernetWhisperSTTService
from cybernet_voice.tts import build_tts
from cybernet_voice.wake import WakeState, WakeWordDetector

AUDIO_IN_SAMPLE_RATE = 16000  # Silero, openWakeWord and Whisper all want 16 kHz
AUDIO_OUT_SAMPLE_RATE = 24000  # Kokoro's native rate


def build_policy(settings: Settings, wake_state: WakeState) -> TurnPolicy:
    return TurnPolicy(
        wake_state=wake_state,
        standdown=StandDownMatcher(
            settings.standdown_phrases,
            fuzzy_threshold=settings.standdown_fuzzy_threshold,
            max_extra_words=settings.standdown_max_extra_words,
            wake_phrases=settings.wake_phrases,
        ),
        ambient=AmbientFilter(
            enabled=settings.ambient_filter_enabled,
            min_words=settings.ambient_min_words,
            followup_min_words=settings.ambient_followup_min_words,
            min_avg_logprob=settings.ambient_min_avg_logprob,
            max_no_speech_prob=settings.ambient_max_no_speech_prob,
            followup_require_address=settings.ambient_followup_require_address,
            ignore_phrases=tuple(settings.ambient_ignore_phrases),
            assistant_names=tuple(settings.wake_phrases) + ("cybernet",),
        ),
        wake_phrases=settings.wake_phrases,
        wake_text_fallback=settings.wake_text_fallback,
        standdown_requires_wake=settings.standdown_requires_wake,
        barge_in_mode=settings.barge_in_mode,
    )


@dataclass
class SessionHandle:
    session: VoiceSession
    worker: PipelineWorker


def build_session(
    connection: SmallWebRTCConnection,
    *,
    settings: Settings,
    registry: ModelRegistry,
    client: OrchestratorClient,
    session_id: str,
) -> SessionHandle:
    if not registry.ready or registry.whisper is None:
        raise RuntimeError("models are not loaded")

    wake_state = WakeState(
        listen_secs=settings.wake_listen_secs,
        followup_secs=settings.followup_window_secs,
        always_awake=not settings.wake_word_enabled,
    )
    reporter = StateReporter(client, enabled=settings.state_reporting_enabled)
    session = VoiceSession(
        session_id=session_id,
        client=client,
        reporter=reporter,
        wake=wake_state,
        heard=HeardTextTracker(words_per_sec=settings.heard_words_per_sec),
    )

    transport = SmallWebRTCTransport(
        webrtc_connection=connection,
        params=TransportParams(audio_in_enabled=True, audio_out_enabled=True),
    )
    vad = VADProcessor(
        vad_analyzer=SileroVADAnalyzer(
            params=VADParams(
                confidence=settings.vad_confidence,
                start_secs=settings.vad_start_secs,
                stop_secs=settings.vad_stop_secs,
                min_volume=settings.vad_min_volume,
            )
        )
    )
    detector = (
        WakeWordDetector(
            settings.wake_word_model,
            settings.wake_word_threshold,
            patience=settings.wake_word_patience,
        )
        if settings.wake_word_enabled
        else None
    )
    pipeline = Pipeline(
        [
            transport.input(),
            vad,
            WakeWordProcessor(session=session, detector=detector, barge_in_mode=settings.barge_in_mode),
            CybernetWhisperSTTService(
                pool=registry.whisper, session=session, speaker=registry.speaker, settings=settings
            ),
            ConversationGate(session=session, policy=build_policy(settings, wake_state), settings=settings),
            OrchestratorLLMProcessor(session=session, settings=settings),
            build_tts(settings, registry.kokoro),
            transport.output(),
            HeardTextProcessor(session=session),
        ]
    )
    worker = PipelineWorker(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=AUDIO_IN_SAMPLE_RATE,
            audio_out_sample_rate=AUDIO_OUT_SAMPLE_RATE,
        ),
        # The wall display stays connected all day; never cancel for silence.
        idle_timeout_secs=None,
    )

    watchdog: list[asyncio.Task[None]] = []

    @transport.event_handler("on_client_connected")
    async def _on_connected(_transport, _client) -> None:
        logger.info(f"Voice client connected (session {session_id})")
        reporter.start()
        reporter.report("listening" if wake_state.always_awake else "idle")
        if not watchdog:
            watchdog.append(asyncio.create_task(watch_input(session, connection, settings)))

    @transport.event_handler("on_client_disconnected")
    async def _on_disconnected(_transport, _client) -> None:
        logger.info(f"Voice client disconnected (session {session_id})")
        for task in watchdog:
            task.cancel()
        reporter.report("idle")
        await worker.cancel(reason="client disconnected")

    return SessionHandle(session=session, worker=worker)


def input_problem(session: VoiceSession, now: float, settings: Settings, started: float) -> str | None:
    """'stalled' when the microphone sends nothing, 'silent' when it sends only zeros."""
    meter = session.meter
    age = meter.audio_age(now)
    stall = settings.audio_stall_secs
    if stall > 0 and (age if age is not None else now - started) > stall:
        return "stalled"
    if meter.silent_since is not None and now - meter.silent_since > settings.audio_silence_warn_secs:
        return "silent"
    return None


async def watch_input(
    session: VoiceSession, connection: SmallWebRTCConnection, settings: Settings, every: float = 5.0
) -> None:
    started = time.monotonic()
    warned_silent = False
    while True:
        await asyncio.sleep(every)
        now = time.monotonic()
        problem = input_problem(session, now, settings, started)
        if problem == "stalled":
            logger.warning(
                f"No microphone audio for {settings.audio_stall_secs:.0f} s on session "
                f"{session.session_id}; closing it so the HUD reconnects"
            )
            with contextlib.suppress(Exception):
                await connection.disconnect()
            return
        if problem == "silent" and not warned_silent:
            warned_silent = True
            logger.warning(
                f"The microphone on session {session.session_id} has sent only silence for "
                f"{settings.audio_silence_warn_secs:.0f} s: it is muted or the wrong input device"
            )
        elif problem is None:
            warned_silent = False


async def run_session(handle: SessionHandle) -> None:
    runner = WorkerRunner(handle_sigint=False)
    try:
        await runner.add_workers(handle.worker)
        await runner.run()
    finally:
        await handle.session.reporter.stop()
        logger.info(f"Voice session {handle.session.session_id} ended")
