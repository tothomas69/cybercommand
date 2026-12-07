"""faster-whisper STT stage built on Pipecat's SegmentedSTTService.

Differences from pipecat's own WhisperSTTService (which we deliberately do
not use):

* the model comes from the shared ``WhisperPool`` (loaded once per process,
  GPU with CPU fallback) instead of being loaded per session;
* each transcript carries a ``SegmentContext`` in ``TranscriptionFrame.result``
  with timing, Whisper confidence and the optional speaker-ID verdict, which
  the conversation gate needs;
* segments spoken while the assistant was asleep can be skipped entirely
  (when stand-down does not need to work without the wake word).

Relies on SegmentedSTTService internals verified against pipecat-ai 1.15.0:
``_segment_count`` (incremented on VAD start) and ``_transcribing_segment``
(set before each ``run_stt`` call).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass

import numpy as np
from loguru import logger
from pipecat.frames.frames import Frame, TranscriptionFrame
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.transcriptions.language import Language
from pipecat.utils.time import time_now_iso8601

from cybernet_voice.ambient import TranscriptInfo
from cybernet_voice.config import Settings
from cybernet_voice.models import WhisperPool
from cybernet_voice.policy import SegmentContext
from cybernet_voice.session import VoiceSession
from cybernet_voice.speaker_id import SpeakerVerifier

MIN_SEGMENT_SECS = 0.3


@dataclass
class _SegmentMeta:
    start: float
    end: float
    bot_active: bool


class CybernetWhisperSTTService(SegmentedSTTService):
    def __init__(
        self,
        *,
        pool: WhisperPool,
        session: VoiceSession,
        speaker: SpeakerVerifier,
        settings: Settings,
        **kwargs,
    ) -> None:
        active = pool.active
        super().__init__(
            settings=STTSettings(model=active.name if active else None, language=settings.stt_language),
            audio_passthrough=False,
            ttfs_p99_latency=1.0,
            **kwargs,
        )
        self._pool = pool
        self._session = session
        self._speaker = speaker
        self._cfg = settings
        self._transcribe_when_asleep = not settings.standdown_requires_wake or settings.wake_text_fallback
        self._segments: dict[int, _SegmentMeta] = {}

    @property
    def wants_wav_segments(self) -> bool:
        return False  # faster-whisper reads raw 16-bit PCM

    def can_generate_metrics(self) -> bool:
        return True

    def language_to_service_language(self, language: Language) -> str | None:
        return str(language.value if isinstance(language, Language) else language).split("-")[0]

    async def _handle_user_started_speaking(self, frame) -> None:
        await super()._handle_user_started_speaking(frame)
        now = time.monotonic()
        self._segments[self._segment_count] = _SegmentMeta(now, now, self._session.bot_active)
        for old in [k for k in self._segments if k < self._segment_count - 8]:
            del self._segments[old]

    async def _handle_user_stopped_speaking(self, frame) -> None:
        meta = self._segments.get(self._segment_count)
        if meta:
            meta.end = time.monotonic()
        await super()._handle_user_stopped_speaking(frame)

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        now = time.monotonic()
        meta = self._segments.pop(self._transcribing_segment, None) or _SegmentMeta(now, now, False)

        if not self._transcribe_when_asleep and not self._session.wake.was_awake_during(meta.start, meta.end):
            logger.debug("Skipping transcription: assistant asleep")
            return
        if len(audio) < int(self.sample_rate * 2 * MIN_SEGMENT_SECS):
            return

        await self.start_processing_metrics()
        audio_float = np.frombuffer(audio, dtype=np.int16).astype(np.float32) / 32768.0
        kwargs = {
            "language": self._cfg.stt_language or None,
            "beam_size": self._cfg.stt_beam_size,
            "condition_on_previous_text": False,
            "hotwords": self._cfg.stt_hotwords or None,
            "initial_prompt": self._cfg.stt_initial_prompt or None,
        }
        try:
            segments, _info, used = await asyncio.to_thread(self._pool.transcribe, audio_float, **kwargs)
        finally:
            await self.stop_processing_metrics()

        kept = [
            s
            for s in segments
            # Whisper's own silence heuristic: high no-speech AND low confidence.
            if not (s.no_speech_prob > self._cfg.ambient_max_no_speech_prob and s.avg_logprob < -1.0)
        ]
        text = " ".join(s.text.strip() for s in kept).strip()
        if not text:
            return

        total = sum(max(s.end - s.start, 0.01) for s in kept)
        info = TranscriptInfo(
            avg_logprob=sum(s.avg_logprob * max(s.end - s.start, 0.01) for s in kept) / total,
            no_speech_prob=max(s.no_speech_prob for s in kept),
        )
        speaker = None
        if self._speaker.enabled:
            speaker = await asyncio.to_thread(self._speaker.verify, audio, self.sample_rate)

        logger.info(f"Heard ({used.device}): {text!r} logprob={info.avg_logprob:.2f}")
        yield TranscriptionFrame(
            text,
            self._user_id,
            time_now_iso8601(),
            _language(self._cfg.stt_language),
            result=SegmentContext(
                start=meta.start,
                end=meta.end,
                info=info,
                speaker=speaker,
                during_bot_speech=meta.bot_active,
            ),
        )


def _language(code: str) -> Language | None:
    try:
        return Language(code) if code else None
    except ValueError:
        return None
