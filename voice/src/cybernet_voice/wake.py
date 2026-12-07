"""Wake word detection (openWakeWord) and the awake/asleep timing model.

``WakeState`` is pure timing logic (monotonic seconds) so it can be unit
tested. ``WakeWordDetector`` wraps openWakeWord, imported lazily.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from loguru import logger

OWW_SAMPLE_RATE = 16000
OWW_CHUNK_SAMPLES = 1280  # 80 ms, the frame size openWakeWord is trained on


@dataclass
class _Interval:
    start: float
    end: float


@dataclass
class WakeState:
    """Tracks when the assistant was awake, so late transcripts are judged fairly.

    Transcription finishes after the speech ends, so the gate asks "was the
    assistant awake while this utterance was spoken?" rather than "is it
    awake now?". A short history of awake intervals answers that.
    """

    listen_secs: float = 8.0
    followup_secs: float = 8.0
    always_awake: bool = False
    history: int = 16
    _intervals: list[_Interval] = field(default_factory=list)
    _wake_times: list[float] = field(default_factory=list)
    _speech_started: float | None = None
    _announced_awake: bool = False
    _prompted_at: float | None = None

    # --- transitions -------------------------------------------------------
    def wake(self, now: float) -> None:
        """Wake word heard."""
        self._wake_times.append(now)
        del self._wake_times[: -self.history]
        self._open(now, now + self.listen_secs)

    def extend(self, now: float, secs: float | None = None) -> None:
        """Stay awake (after a reply, or while a conversation continues)."""
        self._open(now, now + (self.followup_secs if secs is None else secs))

    def sleep(self, now: float) -> None:
        for interval in self._intervals:
            if interval.end > now:
                interval.end = now
        self._announced_awake = False

    def on_speech_start(self, now: float) -> None:
        self._speech_started = now

    def on_speech_stop(self, now: float) -> None:
        self._speech_started = None

    # --- queries -----------------------------------------------------------
    def is_awake(self, now: float) -> bool:
        if self.always_awake:
            return True
        return any(i.start <= now <= i.end for i in self._intervals)

    def was_awake_during(self, start: float, end: float, slack: float = 0.5) -> bool:
        """True if any awake interval overlaps [start - slack, end + slack]."""
        if self.always_awake:
            return True
        return any(i.start <= end + slack and i.end >= start - slack for i in self._intervals)

    def prompted(self, now: float) -> None:
        """The assistant answered a bare wake word ("Yes?") and waits for the request."""
        self._prompted_at = now

    def take_prompt(self, start: float) -> bool:
        """True once, for the first utterance after a "Yes?": it is the request itself."""
        at = self._prompted_at
        if at is not None and at - 0.5 <= start <= at + self.listen_secs + self.followup_secs:
            self._prompted_at = None
            return True
        return False

    def wake_heard_near(self, start: float, end: float, pre_roll: float = 3.0) -> bool:
        """True if the wake word was heard during, or just before, [start, end]."""
        return any(start - pre_roll <= t <= end + 0.5 for t in self._wake_times)

    def poll_expired(self, now: float) -> bool:
        """Return True exactly once when the assistant falls asleep.

        Never reports expiry while the user is mid-utterance.
        """
        awake = self.is_awake(now) or self._speech_started is not None
        if awake:
            self._announced_awake = True
            return False
        if self._announced_awake:
            self._announced_awake = False
            return True
        return False

    def _open(self, start: float, end: float) -> None:
        if self._intervals and self._intervals[-1].end >= start:
            self._intervals[-1].end = max(self._intervals[-1].end, end)
        else:
            self._intervals.append(_Interval(start, end))
            del self._intervals[: -self.history]
        self._announced_awake = True


def resolve_wake_model(spec: str) -> tuple[str, bool]:
    """Return (model reference, is_custom_path) for WAKE_WORD_MODEL.

    A value that is an existing file path is used as a custom model;
    anything else is treated as a pre-trained openWakeWord model name.
    """
    path = Path(os.path.expanduser(spec.strip()))
    if path.suffix in {".onnx", ".tflite"} or path.exists():
        if not path.exists():
            raise FileNotFoundError(f"Custom wake word model not found: {path}")
        return str(path), True
    return spec.strip().replace(" ", "_"), False


def ensure_pretrained_wake_model(name: str) -> None:
    """Download a pre-trained openWakeWord model (plus feature models) if missing."""
    import openwakeword
    from openwakeword.utils import download_models

    info = openwakeword.MODELS.get(name)
    if info is None:
        raise ValueError(f"Unknown pre-trained wake word '{name}'. Options: {sorted(openwakeword.MODELS)}")
    onnx_path = Path(info["model_path"].replace(".tflite", ".onnx"))
    feature_paths = [Path(m["model_path"].replace(".tflite", ".onnx")) for m in openwakeword.FEATURE_MODELS.values()]
    if onnx_path.exists() and all(p.exists() for p in feature_paths):
        return
    logger.info(f"Downloading openWakeWord model '{name}'...")
    download_models(model_names=[Path(info["download_url"]).stem])


def split_wake_models(spec: str) -> list[str]:
    """WAKE_WORD_MODEL may list several models, comma-separated (``hey_jarvis,/models/wake/hey_friday.onnx``)."""
    return [part.strip() for part in spec.split(",") if part.strip()]


class WakeWordDetector:
    """openWakeWord wrapper: feed 16 kHz int16 PCM, get a detection flag back.

    Any of the configured models firing counts as the wake word; ``last_label``
    says which one it was.
    """

    def __init__(
        self,
        model_spec: str,
        threshold: float = 0.6,
        debounce_secs: float = 1.5,
        patience: int = 3,
    ) -> None:
        from openwakeword.model import Model

        refs, labels = [], []
        for spec in split_wake_models(model_spec):
            ref, custom = resolve_wake_model(spec)
            if custom and not ref.endswith(".onnx"):
                # tflite-runtime is excluded from the install (no wheels for py>=3.12).
                raise ValueError("Custom wake word models must be ONNX (.onnx) files")
            if not custom:
                ensure_pretrained_wake_model(ref)
            refs.append(ref)
            labels.append(ref if not custom else Path(ref).stem)
        if not refs:
            raise ValueError("WAKE_WORD_MODEL is empty")
        self._model = Model(wakeword_models=refs, inference_framework="onnx")
        self.label = ",".join(labels)
        self._threshold = threshold
        self._debounce_secs = debounce_secs
        # A single frame over the threshold is often a near-miss ("hey, Travis", a TV
        # line); requiring several in a row filters those while a real wake word,
        # which scores high for most of its length, still fires.
        self._patience = max(1, patience)
        self._streak = 0
        self.peak_score = 0.0  # highest score in the current streak, for the log
        self._buffer = np.zeros(0, dtype=np.int16)
        self._cooldown_samples = 0
        self.last_score = 0.0
        self.last_label = ""

    def process(self, pcm16: bytes) -> bool:
        """Consume audio; return True if the wake word fired in this chunk."""
        samples = np.frombuffer(pcm16, dtype=np.int16)
        self._buffer = np.concatenate([self._buffer, samples])
        fired = False
        while len(self._buffer) >= OWW_CHUNK_SAMPLES:
            chunk, self._buffer = (
                self._buffer[:OWW_CHUNK_SAMPLES],
                self._buffer[OWW_CHUNK_SAMPLES:],
            )
            scores = self._model.predict(chunk)
            label, score = max(scores.items(), key=lambda kv: kv[1]) if scores else ("", 0.0)
            score = float(score)
            if self._cooldown_samples > 0:
                # Frames after a wake don't count, and don't overwrite the score it fired with.
                self._cooldown_samples -= OWW_CHUNK_SAMPLES
                continue
            self.last_score = score
            if score < self._threshold:
                if self._streak:
                    # Log near-misses so the threshold and patience can be tuned from data.
                    logger.debug(
                        f"Wake word near-miss: {self._streak}/{self._patience} frames, peak {self.peak_score:.2f}"
                    )
                self._streak, self.peak_score = 0, 0.0
                continue
            self._streak += 1
            self.peak_score = max(self.peak_score, score)
            if self._streak >= self._patience:
                fired = True
                self.last_label = label
                self.last_score = self.peak_score
                self._streak, self.peak_score = 0, 0.0
                self._cooldown_samples = int(self._debounce_secs * OWW_SAMPLE_RATE)
                self._model.reset()
        return fired
