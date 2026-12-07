import pytest

from cybernet_voice.redact import REDACTED, contains_secret, redact_secrets


@pytest.mark.parametrize(
    "secret",
    [
        "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123456789",
        "sk-proj-AbCdEfGhIjKlMnOpQrStUv",
        "ghp_1234567890abcdefghijABCDEFGHIJ123456",
        "github_pat_11ABCDEFG0123456789_abcdefghijklmnop",
        "glpat-abcdefghij0123456789",
        "xoxb-1234567890-abcdefghij",
        "AKIAIOSFODNN7EXAMPLE",
        "AIza" + "SyA1234567890abcdefghijklmnopqrstuv",  # split so secret scanners skip the fake key
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "0123456789abcdef0123456789abcdef01234567",
        "dGhpcyBpcyBhIHNlY3JldCB0b2tlbiB2YWx1ZTEyMzQ1Ng==",
    ],
)
def test_token_shapes_are_redacted(secret: str) -> None:
    text = f"my key is {secret} thanks"
    out = redact_secrets(text)
    assert secret not in out
    assert REDACTED in out
    assert out.startswith("my key is")


def test_bearer_header_redacted() -> None:
    out = redact_secrets("use Bearer abcdefghijklmnop1234567890")
    assert "abcdefghijklmnop1234567890" not in out


def test_spoken_password_redacted() -> None:
    assert redact_secrets("my password is hunter2 okay") == f"my password is {REDACTED} okay"
    assert redact_secrets("the api key: swordfish") == f"the api key: {REDACTED}"


@pytest.mark.parametrize(
    "text",
    [
        "What's the status of the Gitea stack?",
        "Restart monitoring and tell me when it's back.",
        "How much storage is left on the NAS?",
        "Merge the Renovate PR for postgres 16.4",
        "internationalization",  # long word, no digits
    ],
)
def test_normal_speech_untouched(text: str) -> None:
    assert redact_secrets(text) == text
    assert not contains_secret(text)


def test_empty() -> None:
    assert redact_secrets("") == ""
