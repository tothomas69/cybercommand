"""Environment-driven configuration for the voice service.

Every field maps to an upper-case environment variable of the same name
(for example ``stt_model`` <- ``STT_MODEL``). List fields accept a
comma-separated string. See README.md / .env.example for documentation.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

CommaList = Annotated[list[str], NoDecode]

MIN_TOKEN_LENGTH = 24
# Normalized (lower-case, letters and digits only) fragments that mark a token as
# a placeholder copied from an example file rather than a generated secret.
_PLACEHOLDER_MARKERS = ("changeme", "replaceme", "yourtoken", "placeholder", "example", "secret", "password")


def token_problem(token: str) -> str | None:
    """Why ``token`` is unusable as VOICE_SERVICE_TOKEN, or None if it is fine."""
    if not token:
        return "VOICE_SERVICE_TOKEN is not set"
    normalized = re.sub(r"[^a-z0-9]", "", token.lower())
    if any(marker in normalized for marker in _PLACEHOLDER_MARKERS) or len(set(token)) < 4:
        return "VOICE_SERVICE_TOKEN looks like a placeholder"
    if len(token) < MIN_TOKEN_LENGTH:
        return f"VOICE_SERVICE_TOKEN is shorter than {MIN_TOKEN_LENGTH} characters"
    return None


DEFAULT_IGNORE_PHRASES = [
    # Fillers that never need the orchestrator. Deliberately excludes "yes" /
    # "no" / "okay": the Chief may ask a question and expect a short answer.
    "um",
    "uh",
    "hmm",
    "mm",
    "mhm",
    "thanks",
    "thank you",
    "cheers",
    # Common Whisper hallucinations on noise / silence.
    "thank you for watching",
    "thanks for watching",
    "please subscribe",
    "you",
    "bye",
]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- HTTP server -------------------------------------------------------
    voice_host: str = "0.0.0.0"
    voice_port: int = 8810
    log_level: str = "INFO"
    # Bearer-token auth on every authenticated endpoint (/api/offer, /api/announce,
    # /config, the voice picker, tap-to-talk and the detailed /health). Turning it
    # off leaves all of them open to anyone who can reach the port.
    require_offer_auth: bool = True
    ice_servers: CommaList = Field(default_factory=list)
    cors_origins: CommaList = Field(default_factory=list)

    # --- Orchestrator contract --------------------------------------------
    orchestrator_url: str = "http://localhost:8800"
    voice_service_token: SecretStr = SecretStr("")
    orchestrator_timeout_secs: float = 60.0
    state_reporting_enabled: bool = True
    voice_session_id: str = ""
    orchestrator_error_reply: str = "Sorry, I can't reach Cybernet Command right now."

    # --- Wake word ---------------------------------------------------------
    wake_word_enabled: bool = True
    # One or more models, comma-separated: pre-trained names or .onnx paths.
    wake_word_model: str = "hey_jarvis"
    # openWakeWord's default of 0.5 wakes on ordinary speech and TV audio; 0.6 plus
    # a few frames in a row is far stricter and still catches a normal "Hey Jarvis".
    wake_word_threshold: float = 0.6
    # Consecutive 80 ms frames that must all score at or above the threshold.
    # 1 fires on a single frame; 3 needs about a quarter second of agreement.
    wake_word_patience: int = Field(default=3, ge=1, le=10)
    wake_phrases: CommaList = Field(default_factory=lambda: ["hey jarvis", "jarvis", "hey friday", "friday"])
    wake_text_fallback: bool = False
    wake_listen_secs: float = 8.0
    followup_window_secs: float = 8.0
    # Spoken when the user says only the wake word and pauses. The service then keeps listening
    # for the follow-up window. Empty: say nothing.
    wake_reply: str = "Yes?"
    # Close a session whose microphone has sent no audio for this long, so the HUD
    # reconnects and asks the browser for the microphone again. 0 turns it off.
    audio_stall_secs: float = 20.0
    # Log a warning when the microphone sends only digital silence (all zeros) this long.
    audio_silence_warn_secs: float = 60.0
    barge_in_mode: Literal["wake", "vad", "off"] = "wake"

    # --- VAD ---------------------------------------------------------------
    vad_confidence: float = 0.7
    vad_start_secs: float = 0.2
    vad_stop_secs: float = 0.6  # 0.8 feels sluggish; below ~0.5 cuts sentences at a breath
    vad_min_volume: float = 0.6

    # --- Speech to text ----------------------------------------------------
    stt_device: Literal["auto", "cuda", "cpu"] = "auto"
    stt_model: str = "large-v3-turbo"
    stt_compute_type: str = "int8_float16"
    stt_cpu_model: str = "small.en"
    stt_cpu_compute_type: str = "int8"
    stt_cpu_threads: int = 4
    stt_language: str = "en"
    stt_beam_size: int = 1  # greedy: large-v3-turbo loses almost nothing, saves ~0.1-0.2 s
    stt_gpu_retry_secs: float = 300.0
    stt_hotwords: str = "Cybernet Gitea Portainer Renovate Prometheus Kea Jellyfin Plex"
    stt_initial_prompt: str = ""
    model_dir: Path = Path("/models")

    # --- Text to speech ----------------------------------------------------
    tts_engine: Literal["kokoro", "piper"] = "kokoro"
    kokoro_voice: str = "bm_fable:0.5,bm_george:0.5"
    kokoro_lang: str = "en-gb"
    kokoro_speed: float = 1.0
    kokoro_model_path: Path | None = None
    kokoro_voices_path: Path | None = None
    piper_voice: str = "en_GB-alan-medium"

    # --- Ambient filter ----------------------------------------------------
    ambient_filter_enabled: bool = True
    ambient_min_words: int = 1
    ambient_followup_min_words: int = 1
    ambient_min_avg_logprob: float = -1.0
    ambient_max_no_speech_prob: float = 0.6
    ambient_followup_require_address: bool = True
    ambient_ignore_phrases: CommaList = Field(default_factory=lambda: list(DEFAULT_IGNORE_PHRASES))

    # --- Stand-down (kill switch) ------------------------------------------
    standdown_phrases: CommaList = Field(default_factory=lambda: ["stand down", "cybernet stand down"])
    standdown_fuzzy_threshold: float = 0.82
    standdown_max_extra_words: int = 4
    standdown_requires_wake: bool = False
    standdown_confirmation: str = "Standing down."
    standdown_failure_reply: str = "Stand-down could not reach Cybernet Command. Use the HUD."

    # --- Speaker identification (optional) ---------------------------------
    speaker_id_enabled: bool = False
    speaker_enroll_dir: Path = Path("/data/speakers")
    speaker_id_threshold: float = 0.30
    speaker_id_device: str = "cpu"
    speaker_allowed: CommaList = Field(default_factory=list)

    # --- Barge-in heard-text estimate --------------------------------------
    heard_words_per_sec: float = 2.6

    @field_validator(
        "ice_servers",
        "cors_origins",
        "wake_phrases",
        "ambient_ignore_phrases",
        "standdown_phrases",
        "speaker_allowed",
        mode="before",
    )
    @classmethod
    def _split_commas(cls, value: Any) -> Any:
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        return value

    @field_validator("kokoro_model_path", "kokoro_voices_path", mode="before")
    @classmethod
    def _empty_is_none(cls, value: Any) -> Any:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("orchestrator_url")
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip("/")

    # --- Derived paths -----------------------------------------------------
    @property
    def kokoro_model_file(self) -> Path:
        return self.kokoro_model_path or self.model_dir / "kokoro" / "kokoro-v1.0.onnx"

    @property
    def kokoro_voices_file(self) -> Path:
        return self.kokoro_voices_path or self.model_dir / "kokoro" / "voices-v1.0.bin"

    @property
    def token_problem(self) -> str | None:
        return token_problem(self.voice_service_token.get_secret_value())

    @property
    def service_token(self) -> str:
        """The token callers must present, or "" when it is missing or too weak to use."""
        return "" if self.token_problem else self.voice_service_token.get_secret_value()

    def public_dict(self) -> dict[str, Any]:
        """Effective configuration with secrets removed (for GET /config)."""
        data = self.model_dump(mode="json")
        raw = self.voice_service_token.get_secret_value()
        data["voice_service_token"] = ("invalid" if self.token_problem else "set") if raw else ""
        return data


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
