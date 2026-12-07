"""The wake word must hold above the threshold for several frames in a row."""

import numpy as np

from cybernet_voice.wake import OWW_CHUNK_SAMPLES, WakeWordDetector


class FakeModel:
    """Returns scripted scores, one per 80 ms frame."""

    def __init__(self, scores):
        self.scores = list(scores)

    def predict(self, _chunk):
        return {"hey_jarvis": self.scores.pop(0) if self.scores else 0.0}

    def reset(self):
        pass


def detector(scores, threshold=0.6, patience=3):
    d = WakeWordDetector.__new__(WakeWordDetector)  # skip loading the real model
    d._model, d.label = FakeModel(scores), "hey_jarvis"
    d._threshold, d._debounce_secs, d._patience = threshold, 1.5, patience
    d._buffer, d._cooldown_samples, d._streak = np.zeros(0, dtype=np.int16), 0, 0
    d.last_score, d.peak_score, d.last_label = 0.0, 0.0, ""
    return d


def frames(n):
    return np.zeros(OWW_CHUNK_SAMPLES * n, dtype=np.int16).tobytes()


def test_single_spike_does_not_wake():
    # A single-frame detector would fire on the 0.9 frame.
    d = detector([0.1, 0.9, 0.2, 0.7, 0.1])
    assert d.process(frames(5)) is False


def test_sustained_score_wakes_and_reports_peak():
    d = detector([0.2, 0.65, 0.8, 0.7, 0.1])
    assert d.process(frames(5)) is True
    assert d.last_score == 0.8 and d.last_label == "hey_jarvis"


def test_patience_one_fires_on_a_single_frame():
    assert detector([0.1, 0.9, 0.1], patience=1).process(frames(3)) is True


def test_streak_resets_on_a_dip():
    d = detector([0.7, 0.7, 0.3, 0.7, 0.7, 0.2])
    assert d.process(frames(6)) is False
