"""Strip token-shaped strings from text before it leaves the voice service.

Transcripts are speech, so real secrets are rare, but people do read keys
aloud ("my token is ghp...") and Whisper will happily write them down.
"""

from __future__ import annotations

import re

REDACTED = "[redacted]"

# Ordered: specific vendor formats first, generic shapes last.
_PATTERNS: list[re.Pattern[str]] = [
    # PEM private key blocks.
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    # Anthropic / OpenAI style keys: sk-..., sk-ant-..., sk-proj-...
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    # GitHub tokens.
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    # GitLab, Slack, AWS, Google.
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"),
    # JSON Web Tokens.
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    # "Bearer <token>".
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._\-+/=]{16,}"),
    # Long hex strings (hashes, API keys, Gitea/Portainer tokens).
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    # Long base64 / base64url-ish blobs that mix letters and digits.
    re.compile(r"(?<![A-Za-z0-9+/_\-])(?=[A-Za-z0-9+/_\-]*\d)(?=[A-Za-z0-9+/_\-]*[A-Za-z])[A-Za-z0-9+/_\-]{32,}={0,2}"),
]

# "my password is hunter2" -> "my password is [redacted]".
_SPOKEN_SECRET = re.compile(
    r"(?i)\b(password|passphrase|passcode|pin|secret|token|api key|access key)"
    r"(\s+(?:is|was|=|:)\s*|\s*[:=]\s*)"
    r"(\S+)"
)


def redact_secrets(text: str) -> str:
    """Return ``text`` with anything token-shaped replaced by ``[redacted]``."""
    if not text:
        return text
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _SPOKEN_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    return text


def contains_secret(text: str) -> bool:
    return redact_secrets(text) != text
