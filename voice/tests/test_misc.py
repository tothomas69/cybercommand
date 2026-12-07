"""Config, voice blend parsing, speaker-ID scoring and the HTTP endpoints."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from cybernet_voice.config import Settings, token_problem
from cybernet_voice.models import parse_voice_blend
from cybernet_voice.speaker_id import (
    NullSpeakerVerifier,
    best_match,
    build_speaker_verifier,
    find_enrollment_files,
)
from cybernet_voice.wake import resolve_wake_model, split_wake_models

TOKEN = "Zq3vN8rT1wLp6YdK2mHs9BfX"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORCHESTRATOR_URL", "http://orchestrator:8800/")
    monkeypatch.setenv("VOICE_SERVICE_TOKEN", TOKEN)
    monkeypatch.setenv("STANDDOWN_PHRASES", "stand down, all stop ,")
    monkeypatch.setenv("SPEAKER_ID_ENABLED", "false")
    s = Settings(_env_file=None)
    assert s.orchestrator_url == "http://orchestrator:8800"
    assert s.standdown_phrases == ["stand down", "all stop"]
    public = s.public_dict()
    assert public["voice_service_token"] == "set"
    assert TOKEN not in str(public)


def test_settings_defaults() -> None:
    s = Settings(_env_file=None)
    assert s.voice_port == 8810
    assert s.orchestrator_url == "http://localhost:8800"
    assert s.require_offer_auth is True and s.service_token == ""
    assert s.stt_model == "large-v3-turbo" and s.stt_compute_type == "int8_float16"
    assert s.stt_cpu_model == "small.en"
    assert s.kokoro_voice == "bm_fable:0.5,bm_george:0.5"
    assert s.wake_word_model == "hey_jarvis"
    assert s.speaker_id_enabled is False


def test_parse_voice_blend() -> None:
    assert parse_voice_blend("bm_fable:0.5,bm_george:0.5") == [("bm_fable", 0.5), ("bm_george", 0.5)]
    assert parse_voice_blend("bm_george") == [("bm_george", 1.0)]
    assert parse_voice_blend("a:3, b:1") == [("a", 0.75), ("b", 0.25)]
    with pytest.raises(ValueError):
        parse_voice_blend("")


def test_resolve_wake_model(tmp_path: Path) -> None:
    assert resolve_wake_model("hey_jarvis") == ("hey_jarvis", False)
    assert resolve_wake_model("hey jarvis") == ("hey_jarvis", False)
    custom = tmp_path / "cybernet.onnx"
    custom.write_bytes(b"x")
    assert resolve_wake_model(str(custom)) == (str(custom), True)
    with pytest.raises(FileNotFoundError):
        resolve_wake_model(str(tmp_path / "missing.onnx"))


def test_split_wake_models() -> None:
    assert split_wake_models("hey_jarvis") == ["hey_jarvis"]
    assert split_wake_models(" hey_jarvis , /models/wake/hey_friday.onnx,") == [
        "hey_jarvis",
        "/models/wake/hey_friday.onnx",
    ]
    assert split_wake_models("") == []


def test_speaker_best_match() -> None:
    prints = {"alice": np.array([1.0, 0.0]), "kid": np.array([0.0, 1.0])}
    r = best_match(np.array([0.9, 0.1]), prints, threshold=0.5)
    assert r.accepted and r.speaker == "alice"
    assert not best_match(np.array([0.1, 0.9]), prints, threshold=0.5, allowed={"alice"}).accepted
    assert not best_match(np.array([0.7, 0.7]), prints, threshold=0.9).accepted
    assert not best_match(np.array([1.0, 0.0]), {}, threshold=0.1).accepted


def test_find_enrollment_files(tmp_path: Path) -> None:
    (tmp_path / "alice.wav").write_bytes(b"")
    (tmp_path / "anna").mkdir()
    (tmp_path / "anna" / "1.wav").write_bytes(b"")
    (tmp_path / "anna" / "2.WAV").write_bytes(b"")
    (tmp_path / "notes.txt").write_text("x")
    found = find_enrollment_files(tmp_path)
    assert set(found) == {"alice", "anna"}
    assert len(found["anna"]) == 2


def test_speaker_id_disabled_by_default(tmp_path: Path) -> None:
    v = build_speaker_verifier(False, tmp_path, threshold=0.3)
    assert isinstance(v, NullSpeakerVerifier) and v.verify(b"", 16000) is None


def test_speaker_id_degrades_when_unavailable(tmp_path: Path) -> None:
    # Enabled but speechbrain missing (or no enrollment audio): must disable, not crash.
    v = build_speaker_verifier(True, tmp_path, threshold=0.3)
    assert not v.enabled


@pytest.fixture
def client() -> TestClient:
    from cybernet_voice.server import create_app

    settings = Settings(_env_file=None, voice_service_token=TOKEN, require_offer_auth=True)
    with TestClient(create_app(settings, load_models=False)) as c:
        yield c


def test_health_reports_loading(client: TestClient) -> None:
    body = client.get("/health", headers=AUTH).json()
    assert body["status"] == "loading"
    assert body["ready"] is False
    assert {"gpu_available", "stt", "tts", "wake_word", "speaker_id", "sessions"} <= set(body)
    assert body["wake_word"]["model"] == "hey_jarvis"


def test_health_without_auth_is_a_summary(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200
    assert set(r.json()) == {"status", "version", "ready"}
    wrong = client.get("/health", headers={"Authorization": "Bearer wrong"}).json()
    assert set(wrong) == {"status", "version", "ready"}


def test_config_requires_auth_and_hides_secret(client: TestClient) -> None:
    assert client.get("/config").status_code == 401
    body = client.get("/config", headers=AUTH).json()
    assert body["voice_service_token"] == "set"
    assert body["voice_port"] == 8810
    assert TOKEN not in str(body.values())


def test_non_ascii_auth_header_is_rejected_not_an_error(client: TestClient) -> None:
    r = client.get("/config", headers={"Authorization": "Bearer t\u00f6ken".encode()})
    assert r.status_code == 401


@pytest.mark.parametrize(
    "token",
    ["", "change-me", "CHANGE_ME_CHANGE_ME_CHANGE_ME", "your-token-here-0123456789", "a" * 40, "short-but-random-1"],
)
def test_weak_tokens_are_rejected(token: str) -> None:
    assert token_problem(token) is not None
    assert Settings(_env_file=None, voice_service_token=token).service_token == ""


def test_generated_token_is_accepted() -> None:
    import secrets

    assert token_problem(TOKEN) is None
    assert token_problem(secrets.token_urlsafe(32)) is None


def test_weak_token_locks_every_authenticated_endpoint() -> None:
    from cybernet_voice.server import create_app

    settings = Settings(_env_file=None, voice_service_token="change-me", require_offer_auth=True)
    with TestClient(create_app(settings, load_models=False)) as c:
        auth = {"Authorization": "Bearer change-me"}
        assert c.get("/config", headers=auth).status_code == 401
        assert c.post("/api/offer", json={"sdp": "v=0", "type": "offer"}, headers=auth).status_code == 401
        assert c.post("/api/announce", json={"text": "hi"}, headers=auth).status_code == 401
        assert set(c.get("/health", headers=auth).json()) == {"status", "version", "ready"}


def test_auth_off_opens_every_endpoint() -> None:
    from cybernet_voice.server import create_app

    settings = Settings(_env_file=None, require_offer_auth=False)
    with TestClient(create_app(settings, load_models=False)) as c:
        assert c.get("/config").status_code == 200
        assert "sessions" in c.get("/health").json()


def test_offer_requires_auth_and_ready(client: TestClient) -> None:
    offer = {"sdp": "v=0", "type": "offer"}
    assert client.post("/api/offer", json=offer).status_code == 401
    r = client.post("/api/offer", json=offer, headers=AUTH)
    assert r.status_code == 503  # models not loaded in this test


def test_env_example_parses_to_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    example = Path(__file__).resolve().parents[1] / ".env.example"
    s = Settings(_env_file=str(example))
    defaults = Settings(_env_file=None)
    assert s.kokoro_model_path is None and s.kokoro_voices_path is None
    assert s.ice_servers == []
    assert s.ambient_ignore_phrases == defaults.ambient_ignore_phrases
    # Every documented variable exists on Settings and vice versa.
    documented = {
        line.split("=", 1)[0].strip().lower()
        for line in example.read_text().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert documented == set(Settings.model_fields)
    readme = (example.parent / "README.md").read_text()
    missing = [name.upper() for name in Settings.model_fields if name.upper() not in readme]
    assert not missing, f"README does not document: {missing}"


def test_tap_to_talk_wakes_session():
    import time as _time

    from fastapi.testclient import TestClient

    from cybernet_voice.config import Settings
    from cybernet_voice.server import create_app

    settings = Settings(_env_file=None, voice_service_token=TOKEN, require_offer_auth=True)
    app = create_app(settings, load_models=False)

    class FakeSession:
        woken = None

        def woke(self, now):
            self.woken = now

    with TestClient(app) as client:
        fake = FakeSession()
        app.state.voice.voice_sessions["pc1"] = fake
        assert client.post("/api/sessions/pc1/wake").status_code == 401
        auth = AUTH
        assert client.post("/api/sessions/nope/wake", headers=auth).status_code == 404
        assert client.post("/api/sessions/pc1/wake", headers=auth).json()["ok"] is True
        assert fake.woken is not None and fake.woken <= _time.monotonic()


class _FakeKokoro:
    voices = {"bf_emma": None, "bm_george": None, "bm_fable": None}

    def get_voice_style(self, name):
        import numpy as np

        return np.ones(4, dtype="float32") * (1 if name == "bf_emma" else 2)

    def create(self, text, voice, speed, lang):
        import numpy as np

        return np.zeros(2400, dtype="float32"), 24000


def test_voice_picker_endpoints():
    from fastapi.testclient import TestClient

    from cybernet_voice.config import Settings
    from cybernet_voice.models import KokoroBundle
    from cybernet_voice.server import create_app

    settings = Settings(_env_file=None, voice_service_token=TOKEN, require_offer_auth=True)
    app = create_app(settings, load_models=False)
    auth = AUTH
    with TestClient(app) as client:
        import numpy as np

        bundle = KokoroBundle(kokoro=_FakeKokoro(), style=np.zeros(4, dtype="float32"), voice_label="")
        bundle.set_voice("bm_fable:0.5,bm_george:0.5")
        app.state.voice.registry.kokoro = bundle
        assert client.get("/api/voices").status_code == 401
        listing = client.get("/api/voices", headers=auth).json()
        assert listing["voices"] == ["bf_emma", "bm_fable", "bm_george"]
        r = client.put("/api/tts/voice", headers=auth, json={"voice": "bf_emma", "speed": 0.9})
        assert r.json() == {"current": "bf_emma", "label": "bf_emma:1.00", "speed": 0.9}
        assert bundle.speed == 0.9 and float(bundle.style[0]) == 1.0
        assert client.put("/api/tts/voice", headers=auth, json={"voice": "nope"}).status_code == 400
        wav = client.post("/api/tts/preview", headers=auth, json={"voice": "bm_george"})
        assert wav.headers["content-type"] == "audio/wav" and wav.content[:4] == b"RIFF"
        assert bundle.spec == "bf_emma"  # preview leaves the live voice alone


class _Worker:
    def __init__(self, fail: bool = False) -> None:
        self.frames, self.fail = [], fail

    async def queue_frame(self, frame) -> None:
        if self.fail:
            raise RuntimeError("pipeline gone")
        self.frames.append(frame)


def test_announce_speaks_on_every_live_session(client: TestClient) -> None:
    from pipecat.frames.frames import TTSSpeakFrame

    state = client.app.state.voice
    a, b, dead = _Worker(), _Worker(), _Worker(fail=True)
    state.workers.update({"pc-a": a, "pc-b": b, "pc-dead": dead})
    try:
        auth = AUTH
        assert client.post("/api/announce", json={"text": "hi"}).status_code == 401
        assert client.post("/api/announce", json={"text": "  "}, headers=auth).status_code == 400
        r = client.post(
            "/api/announce",
            json={"text": "Time to leave for the **dentist appointment**."},
            headers=auth,
        )
        assert r.json() == {"sessions": 2}  # the dead one is skipped, not fatal
        frame = a.frames[0]
        assert isinstance(frame, TTSSpeakFrame) and b.frames
        assert frame.text == "Time to leave for the dentist appointment."  # markdown stripped for TTS
        assert frame.append_to_context is False and frame.interruptible is False
    finally:
        state.workers.clear()


def test_announce_with_no_sessions_reports_zero(client: TestClient) -> None:
    r = client.post("/api/announce", json={"text": "hello"}, headers=AUTH)
    assert r.json() == {"sessions": 0}
