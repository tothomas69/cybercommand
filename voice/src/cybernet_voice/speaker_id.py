"""Optional speaker identification (SpeechBrain ECAPA voiceprints).

OFF by default (SPEAKER_ID_ENABLED=false). When enabled, enrollment WAVs are
read from SPEAKER_ENROLL_DIR in either layout:

    speakers/alice.wav               -> speaker "alice"
    speakers/alice/1.wav, 2.wav ...  -> speaker "alice" (embeddings averaged)

Each utterance is embedded and compared (cosine similarity) against every
enrolled voiceprint; the best match is accepted if it clears the threshold
and, when SPEAKER_ALLOWED is set, the speaker is on that list.

If speechbrain/torch are not installed, or no enrollment audio is found, the
feature logs a warning and disables itself. Stand-down never consults this.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from loguru import logger

ECAPA_SOURCE = "speechbrain/spkrec-ecapa-voxceleb"
# Hugging Face commit of ECAPA_SOURCE. Pinned because loading the model also loads
# its hyperparams file, which can execute code.
ECAPA_REVISION = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"
ECAPA_SAMPLE_RATE = 16000


@dataclass(frozen=True)
class SpeakerResult:
    accepted: bool
    speaker: str | None = None
    score: float = 0.0
    error: str | None = None

    def describe(self) -> str:
        if self.error:
            return f"error: {self.error}"
        return f"best={self.speaker or 'unknown'} score={self.score:.2f}"


class SpeakerVerifier(Protocol):
    @property
    def enabled(self) -> bool: ...

    def verify(self, pcm16: bytes, sample_rate: int) -> SpeakerResult | None:
        """Return None when verification is not in use."""
        ...


class NullSpeakerVerifier:
    """Used when speaker ID is disabled: every utterance passes unchecked."""

    enabled = False

    def verify(self, pcm16: bytes, sample_rate: int) -> SpeakerResult | None:
        return None


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


def best_match(
    embedding: np.ndarray,
    voiceprints: dict[str, np.ndarray],
    threshold: float,
    allowed: set[str] | None = None,
) -> SpeakerResult:
    """Pure scoring step, separated out for testing."""
    if not voiceprints:
        return SpeakerResult(False, error="no enrolled speakers")
    scores = {name: cosine(embedding, vp) for name, vp in voiceprints.items()}
    name, score = max(scores.items(), key=lambda kv: kv[1])
    accepted = score >= threshold and (not allowed or name in allowed)
    return SpeakerResult(accepted, speaker=name, score=score)


def find_enrollment_files(directory: Path) -> dict[str, list[Path]]:
    found: dict[str, list[Path]] = {}
    if not directory.is_dir():
        return found
    for path in sorted(directory.iterdir()):
        if path.is_file() and path.suffix.lower() == ".wav":
            found.setdefault(path.stem.lower(), []).append(path)
        elif path.is_dir():
            wavs = sorted(p for p in path.iterdir() if p.suffix.lower() == ".wav")
            if wavs:
                found.setdefault(path.name.lower(), []).extend(wavs)
    return found


class EcapaSpeakerVerifier:
    enabled = True

    def __init__(
        self,
        enroll_dir: Path,
        *,
        threshold: float,
        device: str = "cpu",
        allowed: list[str] | None = None,
        cache_dir: Path | None = None,
        min_seconds: float = 1.0,
    ) -> None:
        # Heavy, optional imports: raise ImportError to the factory if missing.
        import torch
        from speechbrain.inference.speaker import EncoderClassifier
        from speechbrain.utils.fetching import FetchConfig

        self._torch = torch
        self._threshold = threshold
        self._allowed = {a.lower() for a in allowed} if allowed else None
        self._min_samples = int(min_seconds * ECAPA_SAMPLE_RATE)
        self._encoder = EncoderClassifier.from_hparams(
            source=ECAPA_SOURCE,
            savedir=str(cache_dir) if cache_dir else None,
            run_opts={"device": device},
            fetch_config=FetchConfig(revision=ECAPA_REVISION),
        )
        self.voiceprints = self._enroll(enroll_dir)
        if not self.voiceprints:
            raise RuntimeError(f"no enrollment WAV files found in {enroll_dir}")
        logger.info(f"Speaker ID enrolled: {sorted(self.voiceprints)}")

    def _embed(self, audio: np.ndarray) -> np.ndarray:
        tensor = self._torch.from_numpy(audio.astype(np.float32)).unsqueeze(0)
        with self._torch.no_grad():
            emb = self._encoder.encode_batch(tensor)
        return emb.squeeze().cpu().numpy()

    def _enroll(self, directory: Path) -> dict[str, np.ndarray]:
        import soundfile as sf

        prints: dict[str, np.ndarray] = {}
        for name, files in find_enrollment_files(directory).items():
            embeddings = []
            for path in files:
                audio, rate = sf.read(str(path), dtype="float32", always_2d=False)
                if audio.ndim > 1:
                    audio = audio.mean(axis=1)
                if rate != ECAPA_SAMPLE_RATE:
                    audio = _resample(audio, rate, ECAPA_SAMPLE_RATE)
                embeddings.append(self._embed(audio))
            if embeddings:
                prints[name] = np.mean(np.stack(embeddings), axis=0)
        return prints

    def verify(self, pcm16: bytes, sample_rate: int) -> SpeakerResult | None:
        try:
            audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
            if sample_rate != ECAPA_SAMPLE_RATE:
                audio = _resample(audio, sample_rate, ECAPA_SAMPLE_RATE)
            if len(audio) < self._min_samples:
                return SpeakerResult(False, error="utterance too short to identify")
            return best_match(self._embed(audio), self.voiceprints, self._threshold, self._allowed)
        except Exception as exc:  # fail closed, but never crash the pipeline
            logger.warning(f"Speaker ID failed: {exc}")
            return SpeakerResult(False, error=str(exc))


def _resample(audio: np.ndarray, src: int, dst: int) -> np.ndarray:
    import soxr

    return soxr.resample(audio, src, dst)


def build_speaker_verifier(
    enabled: bool,
    enroll_dir: Path,
    *,
    threshold: float,
    device: str = "cpu",
    allowed: list[str] | None = None,
    cache_dir: Path | None = None,
) -> SpeakerVerifier:
    if not enabled:
        return NullSpeakerVerifier()
    try:
        return EcapaSpeakerVerifier(
            enroll_dir, threshold=threshold, device=device, allowed=allowed, cache_dir=cache_dir
        )
    except ImportError as exc:
        logger.warning(
            f"SPEAKER_ID_ENABLED but speechbrain/torch are not installed ({exc}); "
            "speaker ID disabled. Install the 'speaker' extra to use it."
        )
    except Exception as exc:
        logger.warning(f"Speaker ID disabled: {exc}")
    return NullSpeakerVerifier()
