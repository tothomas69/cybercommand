"""The microphone watchdog: a HUD whose mic dies must not hold a dead session open."""

from __future__ import annotations

from types import SimpleNamespace

from cybernet_voice.pipeline import input_problem
from cybernet_voice.session import InputMeter


def settings(stall: float = 20.0, silence: float = 60.0):
    return SimpleNamespace(audio_stall_secs=stall, audio_silence_warn_secs=silence)


def session_with(meter: InputMeter):
    return SimpleNamespace(meter=meter)


def test_meter_tracks_age_and_level() -> None:
    m = InputMeter()
    assert m.audio_age(5.0) is None and m.peak_dbfs() is None
    m.add(1.0, 16384)
    assert m.audio_age(3.5) == 2.5
    assert m.peak_dbfs() == -6.0


def test_no_audio_at_all_is_a_stall() -> None:
    s = session_with(InputMeter())
    assert input_problem(s, 10.0, settings(), started=0.0) is None
    assert input_problem(s, 25.0, settings(), started=0.0) == "stalled"


def test_audio_that_stops_is_a_stall() -> None:
    m = InputMeter()
    m.add(100.0, 500)
    s = session_with(m)
    assert input_problem(s, 110.0, settings(), started=0.0) is None
    assert input_problem(s, 121.0, settings(), started=0.0) == "stalled"


def test_stall_check_can_be_turned_off() -> None:
    assert input_problem(session_with(InputMeter()), 999.0, settings(stall=0), started=0.0) is None


def test_digital_silence_is_reported_but_quiet_rooms_are_not() -> None:
    silent, quiet = InputMeter(), InputMeter()
    t = 0.0
    while t < 70.0:
        silent.add(t, 1)  # dither on a dead input (MacBook lid closed)
        quiet.add(t, 12)  # a quiet room still has a noise floor
        t += 0.02
    assert input_problem(session_with(silent), t, settings(), started=0.0) == "silent"
    assert input_problem(session_with(quiet), t, settings(), started=0.0) is None


def test_sound_after_silence_clears_it() -> None:
    m = InputMeter()
    t = 0.0
    while t < 70.0:
        m.add(t, 0)
        t += 0.02
    while t < 75.0:
        m.add(t, 2000)
        t += 0.02
    assert m.silent_since is None
