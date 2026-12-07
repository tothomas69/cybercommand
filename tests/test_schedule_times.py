"""Schedule times are stored as zero-padded 24-hour HH:MM."""

import pytest
from pydantic import ValidationError

from cybernet.config import AgentsConfig, ReolinkConfig


@pytest.mark.parametrize(
	("typed", "stored"),
	[
		("705", "07:05"),
		("0705", "07:05"),
		("7:05", "07:05"),
		("07:05", "07:05"),
		(" 22:30 ", "22:30"),
		("7.05", "07:05"),
		("0000", "00:00"),
	],
)
def test_times_are_normalised(typed: str, stored: str) -> None:
	cfg = AgentsConfig(brief_time=typed, daily_note_time=typed)
	assert cfg.brief_time == stored
	assert cfg.daily_note_time == stored


@pytest.mark.parametrize("bad", ["25:00", "7:5", "12:60", "seven", "70500", "", "7"])
def test_bad_times_are_rejected(bad: str) -> None:
	with pytest.raises(ValidationError):
		AgentsConfig(daily_note_time=bad)


def test_stored_value_without_colon_is_repaired_on_load() -> None:
	# A config saved before this fix ("0705") must load as a time the scheduler can compare.
	assert AgentsConfig.model_validate({"daily_note_time": "0705"}).daily_note_time == "07:05"


def test_camera_window_uses_the_same_rule() -> None:
	cfg = ReolinkConfig(window_start="2200", window_end="7:00")
	assert (cfg.window_start, cfg.window_end) == ("22:00", "07:00")
	with pytest.raises(ValidationError):
		ReolinkConfig(window_end="7")
