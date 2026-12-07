"""Text-to-speech stage: Kokoro with a voice blend (default), Piper optional.

Pipecat's KokoroTTSService accepts only a single named voice and loads the
ONNX model per instance. ``BlendedKokoroTTSService`` follows the same
implementation (pipecat-ai 1.15.0 ``services/kokoro/tts.py``) but synthesizes
with a pre-mixed style vector from the shared ``KokoroBundle``.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator

import numpy as np
from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import ErrorFrame, Frame, TTSAudioRawFrame
from pipecat.services.kokoro.tts import KokoroTTSSettings
from pipecat.services.tts_service import TTSService

from cybernet_voice.config import Settings
from cybernet_voice.models import KokoroBundle


class BlendedKokoroTTSService(TTSService):
    def __init__(self, *, bundle: KokoroBundle, lang: str = "en-gb", speed: float = 1.0, **kwargs) -> None:
        super().__init__(
            push_start_frame=True,
            push_stop_frames=True,
            settings=KokoroTTSSettings(model=None, voice=bundle.voice_label, language=lang, speed=speed),
            **kwargs,
        )
        self._bundle = bundle
        self._lang = lang
        self._speed = speed
        self._resampler = create_stream_resampler()

    def can_generate_metrics(self) -> bool:
        return True

    async def run_tts(self, text: str, context_id: str) -> AsyncGenerator[Frame, None]:
        try:
            await self.start_tts_usage_metrics(text)
            stream = self._bundle.kokoro.create_stream(
                text, voice=self._bundle.style, lang=self._lang, speed=self._bundle.speed
            )
            async for samples, sample_rate in stream:
                await self.stop_ttfb_metrics()
                audio_int16 = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
                audio = await self._resampler.resample(audio_int16, sample_rate, self.sample_rate)
                yield TTSAudioRawFrame(audio=audio, sample_rate=self.sample_rate, num_channels=1, context_id=context_id)
        except Exception as exc:
            logger.error(f"Kokoro synthesis failed: {exc}")
            yield ErrorFrame(error=f"Kokoro synthesis failed: {exc}")
        finally:
            await self.stop_ttfb_metrics()


def build_tts(settings: Settings, bundle: KokoroBundle | None) -> TTSService:
    if settings.tts_engine == "piper":
        try:
            from pipecat.services.piper.tts import PiperTTSService
        except ImportError as exc:
            raise RuntimeError("TTS_ENGINE=piper needs the 'piper' extra installed") from exc
        return PiperTTSService(
            settings=PiperTTSService.Settings(voice=settings.piper_voice),
            download_dir=settings.model_dir / "piper",
        )
    if bundle is None:
        raise RuntimeError("Kokoro model not loaded")
    return BlendedKokoroTTSService(bundle=bundle, lang=settings.kokoro_lang, speed=settings.kokoro_speed)
