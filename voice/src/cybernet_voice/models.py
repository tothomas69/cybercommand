"""Process-wide model registry.

Models are loaded once at startup and shared by every WebRTC session, so a
reconnecting HUD does not reload Whisper into VRAM. Heavy imports are lazy.

Whisper runs on the GPU when CUDA is available and falls back to a small CPU
model when it is not, when the GPU model fails to load (e.g. another
workload holds the VRAM), or when a GPU transcription fails at runtime (CUDA OOM). After
a runtime fallback the GPU is retried every STT_GPU_RETRY_SECS.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from loguru import logger

from cybernet_voice.config import Settings
from cybernet_voice.speaker_id import NullSpeakerVerifier, SpeakerVerifier, build_speaker_verifier


def cuda_device_count() -> int:
    try:
        import ctranslate2

        return int(ctranslate2.get_cuda_device_count())
    except Exception as exc:  # no CUDA libs, driver missing, ...
        logger.debug(f"CUDA probe failed: {exc}")
        return 0


@dataclass
class LoadedWhisper:
    model: Any
    name: str
    device: str
    compute_type: str


@dataclass
class WhisperPool:
    """Primary (GPU) and fallback (CPU) faster-whisper models."""

    settings: Settings
    gpu: LoadedWhisper | None = None
    cpu: LoadedWhisper | None = None
    gpu_failed_at: float | None = None
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _cpu_lock: threading.Lock = field(default_factory=threading.Lock)

    def load(self) -> None:
        s = self.settings
        want_gpu = s.stt_device == "cuda" or (s.stt_device == "auto" and cuda_device_count() > 0)
        if want_gpu:
            try:
                self.gpu = self._load(s.stt_model, "cuda", s.stt_compute_type)
            except Exception as exc:
                logger.warning(f"GPU Whisper load failed ({exc}); falling back to CPU model")
                self.gpu_failed_at = time.monotonic()
        if self.gpu is None:
            self._ensure_cpu()

    def _load(self, name: str, device: str, compute_type: str) -> LoadedWhisper:
        from faster_whisper import WhisperModel

        logger.info(f"Loading Whisper '{name}' on {device} ({compute_type})...")
        kwargs: dict[str, Any] = {"device": device, "compute_type": compute_type}
        if device == "cpu":
            kwargs["cpu_threads"] = self.settings.stt_cpu_threads
        root = self.settings.model_dir / "whisper"
        if self.settings.model_dir.exists():
            kwargs["download_root"] = str(root)
        model = WhisperModel(name, **kwargs)
        logger.info(f"Loaded Whisper '{name}' on {device}")
        return LoadedWhisper(model, name, device, compute_type)

    def _ensure_cpu(self) -> LoadedWhisper:
        with self._cpu_lock:
            if self.cpu is None:
                s = self.settings
                self.cpu = self._load(s.stt_cpu_model, "cpu", s.stt_cpu_compute_type)
            return self.cpu

    @property
    def active(self) -> LoadedWhisper | None:
        if self.gpu is not None and self.gpu_failed_at is None:
            return self.gpu
        return self.cpu or self.gpu

    def transcribe(self, audio: np.ndarray, **kwargs: Any) -> tuple[list[Any], Any, LoadedWhisper]:
        """Blocking transcription (call from a worker thread)."""
        with self._lock:
            if self.gpu is not None:
                retry_due = (
                    self.gpu_failed_at is None
                    or time.monotonic() - self.gpu_failed_at > self.settings.stt_gpu_retry_secs
                )
                if retry_due:
                    try:
                        segments, info = self.gpu.model.transcribe(audio, **kwargs)
                        result = list(segments)
                        self.gpu_failed_at = None
                        return result, info, self.gpu
                    except Exception as exc:
                        logger.warning(f"GPU transcription failed ({exc}); using CPU fallback")
                        self.gpu_failed_at = time.monotonic()
            cpu = self._ensure_cpu()
            segments, info = cpu.model.transcribe(audio, **kwargs)
            return list(segments), info, cpu


@dataclass
class KokoroBundle:
    """Loaded Kokoro model plus the current voice. Every session's TTS stage holds
    this same object, so set_voice() changes the voice for live sessions too."""

    kokoro: Any
    style: np.ndarray
    voice_label: str
    spec: str = ""
    speed: float = 1.0

    def voices(self) -> list[str]:
        return sorted(self.kokoro.voices)

    def style_for(self, spec: str) -> tuple[np.ndarray, str]:
        blend = parse_voice_blend(spec)
        missing = [name for name, _ in blend if name not in self.kokoro.voices]
        if missing:
            raise ValueError(f"Kokoro voices not found: {missing}")
        style = sum(self.kokoro.get_voice_style(name) * weight for name, weight in blend)
        label = "+".join(f"{name}:{weight:.2f}" for name, weight in blend)
        return np.asarray(style, dtype=np.float32), label

    def set_voice(self, spec: str, speed: float | None = None) -> None:
        self.style, self.voice_label = self.style_for(spec)
        self.spec = spec
        if speed is not None:
            if not 0.5 <= speed <= 2.0:
                raise ValueError("speed must be between 0.5 and 2.0")
            self.speed = speed
        logger.info(f"Kokoro voice: {self.voice_label} at speed {self.speed}")


def parse_voice_blend(spec: str) -> list[tuple[str, float]]:
    """Parse "bm_fable:0.5,bm_george:0.5" (or "bm_george") into normalized weights."""
    parts: list[tuple[str, float]] = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        name, _, weight = item.partition(":")
        parts.append((name.strip(), float(weight) if weight.strip() else 1.0))
    if not parts:
        raise ValueError("KOKORO_VOICE is empty")
    total = sum(w for _, w in parts)
    if total <= 0:
        raise ValueError(f"KOKORO_VOICE weights must be positive: {spec!r}")
    return [(name, w / total) for name, w in parts]


# SHA-256 of the kokoro-onnx "model-files-v1.0" release assets that Pipecat's
# KOKORO_MODEL_URL / KOKORO_VOICES_URL point at.
KOKORO_SHA256 = {
    "kokoro-v1.0.onnx": "7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5",
    "voices-v1.0.bin": "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}


def _download(url: str, dest: Path, sha256: str | None = None) -> None:
    """Download ``url`` to ``dest`` atomically, verifying ``sha256`` when given."""
    import httpx

    logger.info(f"Downloading {url} -> {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    digest = hashlib.sha256()
    with httpx.stream("GET", url, follow_redirects=True, timeout=300) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_bytes(1 << 20):
                digest.update(chunk)
                fh.write(chunk)
    if sha256 is not None and digest.hexdigest() != sha256:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"Checksum mismatch for {url}: expected {sha256}, got {digest.hexdigest()}")
    tmp.replace(dest)


def load_kokoro(settings: Settings) -> KokoroBundle:
    from kokoro_onnx import Kokoro
    from pipecat.services.kokoro.tts import KOKORO_MODEL_URL, KOKORO_VOICES_URL

    model_file, voices_file = settings.kokoro_model_file, settings.kokoro_voices_file
    # Only the default files are pinned; a custom KOKORO_MODEL_PATH is the operator's choice.
    if not model_file.exists():
        _download(KOKORO_MODEL_URL, model_file, KOKORO_SHA256.get(Path(KOKORO_MODEL_URL).name))
    if not voices_file.exists():
        _download(KOKORO_VOICES_URL, voices_file, KOKORO_SHA256.get(Path(KOKORO_VOICES_URL).name))
    kokoro = Kokoro(str(model_file), str(voices_file))
    bundle = KokoroBundle(kokoro=kokoro, style=np.zeros(1, dtype=np.float32), voice_label="")
    bundle.set_voice(settings.kokoro_voice, settings.kokoro_speed)
    return bundle


@dataclass
class ModelRegistry:
    settings: Settings
    whisper: WhisperPool | None = None
    kokoro: KokoroBundle | None = None
    speaker: SpeakerVerifier = field(default_factory=NullSpeakerVerifier)
    wake_label: str = ""
    ready: bool = False
    error: str | None = None
    gpu_available: bool = False

    def load_all(self) -> None:
        """Blocking: load every model. Run in a thread at startup."""
        s = self.settings
        try:
            if s.model_dir.exists():
                os.environ.setdefault("HF_HOME", str(s.model_dir / "hf"))
            self.gpu_available = cuda_device_count() > 0
            logger.info(f"CUDA devices: {cuda_device_count()}")

            if s.wake_word_enabled:
                from cybernet_voice.wake import WakeWordDetector

                # Validates/downloads the model; sessions create their own detector.
                self.wake_label = WakeWordDetector(s.wake_word_model, s.wake_word_threshold).label

            pool = WhisperPool(s)
            pool.load()
            self.whisper = pool

            if s.tts_engine == "kokoro":
                self.kokoro = load_kokoro(s)

            self.speaker = build_speaker_verifier(
                s.speaker_id_enabled,
                s.speaker_enroll_dir,
                threshold=s.speaker_id_threshold,
                device=s.speaker_id_device,
                allowed=s.speaker_allowed,
                cache_dir=s.model_dir / "speechbrain" if s.model_dir.exists() else None,
            )
            self.ready = True
            logger.info("All voice models loaded")
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            logger.exception("Model loading failed")

    def health(self) -> dict[str, Any]:
        active = self.whisper.active if self.whisper else None
        return {
            "ready": self.ready,
            "error": self.error,
            "gpu_available": self.gpu_available,
            "stt": {
                "model": active.name if active else None,
                "device": active.device if active else None,
                "compute_type": active.compute_type if active else None,
                "gpu_model_loaded": bool(self.whisper and self.whisper.gpu),
                "cpu_fallback_loaded": bool(self.whisper and self.whisper.cpu),
                "gpu_degraded": bool(self.whisper and self.whisper.gpu and self.whisper.gpu_failed_at),
            },
            "tts": {
                "engine": self.settings.tts_engine,
                "voice": self.kokoro.voice_label if self.kokoro else self.settings.piper_voice,
                "loaded": bool(self.kokoro) or self.settings.tts_engine == "piper",
            },
            "wake_word": {
                "enabled": self.settings.wake_word_enabled,
                "model": self.wake_label or self.settings.wake_word_model,
                "threshold": self.settings.wake_word_threshold,
                "patience": self.settings.wake_word_patience,
            },
            "speaker_id": {"enabled": self.speaker.enabled},
        }
