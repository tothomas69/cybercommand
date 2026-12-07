"""Per-connection conversation state shared by the pipeline processors.

Kept free of Pipecat imports so the state machine can be unit tested.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from cybernet_voice.heard import HeardSnapshot, HeardTextTracker
from cybernet_voice.orchestrator_client import OrchestratorClient, StateReporter
from cybernet_voice.wake import WakeState


@dataclass
class InputMeter:
    """What the microphone is actually sending: when audio last arrived and how loud.

    A HUD whose microphone dies (sleep, a device change, another app taking the mic)
    can keep its WebRTC connection up while sending nothing, or only digital silence.
    """

    last_frame: float | None = None
    peak: int = 0  # loudest sample in the current window (int16)
    window_start: float = 0.0
    last_peak: int = 0  # peak of the last finished window
    silent_since: float | None = None  # first window of digital silence
    WINDOW_SECS = 2.0
    # A peak of 1-2 (about -84 dBFS) is dither on a dead input, such as a MacBook's
    # built-in microphone with the lid closed. A real room never gets that quiet.
    SILENT_PEAK = 2

    def add(self, now: float, peak: int) -> None:
        self.last_frame = now
        if now - self.window_start >= self.WINDOW_SECS:
            self.last_peak = self.peak
            if self.peak <= self.SILENT_PEAK:
                if self.silent_since is None:
                    self.silent_since = self.window_start or now
            else:
                self.silent_since = None
            self.peak, self.window_start = 0, now
        self.peak = max(self.peak, peak)

    def audio_age(self, now: float) -> float | None:
        return None if self.last_frame is None else now - self.last_frame

    def peak_dbfs(self) -> float | None:
        import math

        level = max(self.peak, self.last_peak)
        return None if self.last_frame is None else (round(20 * math.log10(level / 32768), 1) if level else -120.0)


@dataclass
class VoiceSession:
    session_id: str
    client: OrchestratorClient
    reporter: StateReporter
    wake: WakeState
    heard: HeardTextTracker = field(default_factory=HeardTextTracker)
    meter: InputMeter = field(default_factory=InputMeter)
    thinking: bool = False
    bot_speaking: bool = False
    _sleep_after_speech: bool = False

    @property
    def bot_active(self) -> bool:
        """Thinking, speaking, or a reply is still queued for playback."""
        return self.thinking or self.bot_speaking or self.heard.active

    # --- wake --------------------------------------------------------------
    def woke(self, now: float) -> None:
        self.wake.wake(now)
        if not self.bot_active:
            self.reporter.report("listening")

    def fell_asleep(self) -> None:
        self.reporter.report("idle")

    def stood_down(self, now: float) -> None:
        """Kill switch called: go to sleep, and stay asleep after the confirmation."""
        self._sleep_after_speech = True
        self.wake.sleep(now)
        self.reporter.report("idle")

    # --- reply lifecycle ---------------------------------------------------
    def reply_started(self, user_text: str) -> None:
        self.thinking = True
        self.heard.begin()
        self.reporter.report("thinking", text=user_text)

    def reply_text_complete(self) -> None:
        """All reply text has been received from the orchestrator."""
        self.thinking = False

    def bot_started_speaking(self) -> None:
        self.bot_speaking = True
        text = self.heard.snapshot().planned if self.heard.active else ""
        self.reporter.report("speaking", text=text or None)

    def bot_stopped_speaking(self, now: float) -> None:
        self.bot_speaking = False
        if self._sleep_after_speech:
            self._sleep_after_speech = False
            self.wake.sleep(now)
            self.reporter.report("idle")
            return
        if not self.thinking and not self.heard.active:
            # Speech outside a reply (e.g. the stand-down confirmation).
            self.reporter.report("listening" if self.wake.is_awake(now) else "idle")

    def reply_finished(self, now: float) -> None:
        """The last sentence of the reply has been played."""
        self.heard.end()
        self.thinking = False
        self.wake.extend(now)
        self.reporter.report("listening")

    def interrupted(self, now: float) -> HeardSnapshot | None:
        """The user barged in. Report how much of the reply they heard."""
        if not self.bot_active:
            return None
        snapshot = self.heard.snapshot()
        self.heard.end()
        self.thinking = False
        self.bot_speaking = False  # the output transport is about to go quiet
        self.wake.extend(now)
        self.reporter.report("listening", text=snapshot.planned or None, heard=snapshot.heard)
        return snapshot
