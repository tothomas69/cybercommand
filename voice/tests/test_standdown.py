import pytest

from cybernet_voice.standdown import StandDownMatcher


@pytest.fixture
def matcher() -> StandDownMatcher:
    return StandDownMatcher(
        ["stand down", "cybernet stand down"],
        wake_phrases=["hey jarvis", "jarvis"],
    )


@pytest.mark.parametrize(
    "text",
    [
        "Stand down.",
        "STAND DOWN!",
        "stand down",
        "Cybernet, stand down.",
        "Hey Jarvis, stand down now.",
        "Jarvis stand down please",
        "stand-down",
        "Standown.",  # Whisper merging words
        "Stand dawn.",  # mis-hearing
        "Okay stand down, stand down.",
    ],
)
def test_matches(matcher: StandDownMatcher, text: str) -> None:
    assert matcher.match(text) is not None


@pytest.mark.parametrize(
    "text",
    [
        "Stand up.",
        "I understand how it works.",
        "What's the status of the Gitea stack?",
        "The general told the troops to stand down after the long battle ended",
        "Sounds good.",
        "",
    ],
)
def test_does_not_match(matcher: StandDownMatcher, text: str) -> None:
    assert matcher.match(text) is None


def test_custom_phrase() -> None:
    m = StandDownMatcher(["all stop"])
    assert m.match("All stop!") is not None
    assert m.match("stand down") is None
