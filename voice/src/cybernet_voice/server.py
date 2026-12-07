"""FastAPI app: WebRTC signaling, health and config endpoints (port 8810)."""

from __future__ import annotations

import asyncio
import hmac
import sys
import time
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from loguru import logger

from cybernet_voice import __version__
from cybernet_voice.config import Settings, get_settings
from cybernet_voice.models import ModelRegistry
from cybernet_voice.orchestrator_client import OrchestratorClient


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.registry = ModelRegistry(settings)
        self.client = OrchestratorClient(
            settings.orchestrator_url,
            settings.service_token,
            converse_timeout=settings.orchestrator_timeout_secs,
        )
        self.webrtc: Any = None  # SmallWebRTCRequestHandler, created lazily
        self.sessions: dict[str, asyncio.Task[None]] = {}
        # pc_id -> live conversation state, so the HUD's tap-to-talk can wake a session
        self.voice_sessions: dict[str, Any] = {}
        # pc_id -> running PipelineWorker, so /api/announce can make a session speak
        self.workers: dict[str, Any] = {}
        self.load_task: asyncio.Task[None] | None = None
        self.voice_task: asyncio.Task[None] | None = None


def _state(request: Request) -> AppState:
    return request.app.state.voice


def _authorized(request: Request) -> bool:
    """True if the request carries the service token, or auth is turned off.

    A missing or weak VOICE_SERVICE_TOKEN rejects every caller rather than
    letting a guessable value through.
    """
    settings = _state(request).settings
    if not settings.require_offer_auth:
        return True
    expected = settings.service_token
    if not expected:
        return False
    supplied = request.headers.get("authorization", "")
    # Compare bytes: compare_digest rejects non-ASCII str, which would turn a bad header into a 500.
    return hmac.compare_digest(supplied.encode(), f"Bearer {expected}".encode())


def _check_auth(request: Request) -> None:
    if not _authorized(request):
        raise HTTPException(status_code=401, detail="unauthorized")


def _webrtc_handler(state: AppState) -> Any:
    if state.webrtc is None:
        from pipecat.transports.smallwebrtc.connection import IceServer
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequestHandler

        ice = [IceServer(urls=url) for url in state.settings.ice_servers] or None
        state.webrtc = SmallWebRTCRequestHandler(ice_servers=ice)
    return state.webrtc


async def _apply_saved_voice(state: AppState) -> None:
    """Once models are loaded, switch to the voice saved in the Cybernet console."""
    if state.load_task is not None:
        await state.load_task
    bundle = state.registry.kokoro
    if bundle is None:
        return
    saved = await state.client.voice_settings()
    if not saved or not saved.get("tts_voice"):
        return
    try:
        bundle.set_voice(str(saved["tts_voice"]), float(saved.get("tts_speed") or bundle.speed))
    except ValueError as exc:
        logger.warning(f"Saved voice not usable, keeping {bundle.voice_label}: {exc}")


def _wav_bytes(samples: Any, sample_rate: int) -> bytes:
    import io
    import wave

    import numpy as np

    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


def create_app(settings: Settings | None = None, *, load_models: bool = True) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if not settings.require_offer_auth:
            logger.warning("REQUIRE_OFFER_AUTH=false: every API endpoint is open to anyone who can reach this port")
        elif problem := settings.token_problem:
            logger.error(
                f"{problem}; all authenticated endpoints will answer 401. Generate a token with: "
                'python -c "import secrets; print(secrets.token_urlsafe(32))"'
            )
        state = AppState(settings)
        app.state.voice = state
        if load_models:
            # Load in a thread so /health answers (ready=false) while models load.
            state.load_task = asyncio.create_task(asyncio.to_thread(state.registry.load_all))
            state.voice_task = asyncio.create_task(_apply_saved_voice(state))
        yield
        for task in state.sessions.values():
            task.cancel()
        if state.webrtc is not None:
            await state.webrtc.close()
        await state.client.aclose()

    app = FastAPI(title="Cybernet Command voice", version=__version__, lifespan=lifespan)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "PATCH"],
            allow_headers=["*"],
        )

    @app.get("/")
    async def root() -> dict[str, Any]:
        # People open this URL in a browser; say what it is instead of a bare 404.
        return {
            "service": "cybernet-voice",
            "status": "running",
            "note": "This is the voice API, not a page. Put this URL in the Cybernet console "
            "(Integrations > Voice) and talk through the HUD's mic button.",
            "health": "/health",
        }

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        """Liveness for anyone; model and per-session detail only for authenticated callers."""
        state = _state(request)
        summary = {
            "status": "ok" if state.registry.ready else ("error" if state.registry.error else "loading"),
            "version": __version__,
            "ready": state.registry.ready,
        }
        if not _authorized(request):
            return summary
        now = time.monotonic()
        return {
            **summary,
            "active_sessions": len(state.sessions),
            "sessions": [
                {
                    "pc_id": pc_id,
                    "audio_age_s": None if (age := s.meter.audio_age(now)) is None else round(age, 1),
                    "input_peak_dbfs": s.meter.peak_dbfs(),
                    "awake": s.wake.is_awake(now),
                }
                for pc_id, s in state.voice_sessions.items()
            ],
            **state.registry.health(),
        }

    @app.get("/config", dependencies=[Depends(_check_auth)])
    async def config(request: Request) -> dict[str, Any]:
        return _state(request).settings.public_dict()

    @app.post("/api/offer", dependencies=[Depends(_check_auth)])
    async def offer(request: Request) -> dict[str, Any]:
        """Standard Pipecat SmallWebRTC signaling (the orchestrator proxies the HUD here)."""
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCRequest

        state = _state(request)
        if not state.registry.ready:
            raise HTTPException(status_code=503, detail=state.registry.error or "models loading")
        body = await request.json()
        try:
            webrtc_request = SmallWebRTCRequest.from_dict(
                {
                    k: body.get(k)
                    for k in ("sdp", "type", "pc_id", "restart_pc", "request_data", "requestData")
                    if k in body
                }
            )
        except TypeError as exc:
            raise HTTPException(status_code=400, detail=f"invalid offer: {exc}") from exc

        request_data = webrtc_request.request_data if isinstance(webrtc_request.request_data, dict) else {}

        async def on_connection(connection: Any) -> None:
            from cybernet_voice.pipeline import build_session, run_session

            session_id = (
                state.settings.voice_session_id
                or str(request_data.get("session_id") or "")
                or f"voice-{connection.pc_id}"
            )
            handle = build_session(
                connection,
                settings=state.settings,
                registry=state.registry,
                client=state.client,
                session_id=session_id,
            )

            state.voice_sessions[connection.pc_id] = handle.session
            state.workers[connection.pc_id] = handle.worker

            async def _run() -> None:
                try:
                    await run_session(handle)
                finally:
                    state.sessions.pop(connection.pc_id, None)
                    state.voice_sessions.pop(connection.pc_id, None)
                    state.workers.pop(connection.pc_id, None)

            state.sessions[connection.pc_id] = asyncio.create_task(_run(), name=f"voice-{connection.pc_id}")

        answer = await _webrtc_handler(state).handle_web_request(
            request=webrtc_request, webrtc_connection_callback=on_connection
        )
        if answer is None:
            raise HTTPException(status_code=500, detail="no SDP answer")
        return answer

    def _kokoro(request: Request) -> Any:
        bundle = _state(request).registry.kokoro
        if bundle is None:
            raise HTTPException(status_code=503, detail="Kokoro is not loaded")
        return bundle

    @app.get("/api/voices", dependencies=[Depends(_check_auth)])
    async def list_voices(request: Request) -> dict[str, Any]:
        bundle = _kokoro(request)
        return {"current": bundle.spec, "label": bundle.voice_label, "speed": bundle.speed, "voices": bundle.voices()}

    @app.put("/api/tts/voice", dependencies=[Depends(_check_auth)])
    async def set_voice(request: Request) -> dict[str, Any]:
        """Switch the voice for every session, live."""
        bundle = _kokoro(request)
        body = await request.json()
        try:
            speed = body.get("speed")
            bundle.set_voice(str(body.get("voice") or ""), float(speed) if speed is not None else None)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"current": bundle.spec, "label": bundle.voice_label, "speed": bundle.speed}

    @app.post("/api/tts/preview", dependencies=[Depends(_check_auth)])
    async def preview_voice(request: Request) -> Response:
        """Speak a sample in any voice without changing the live one. Returns WAV."""
        bundle = _kokoro(request)
        body = await request.json()
        text = str(body.get("text") or "Good evening. All systems are nominal, and nothing needs you tonight.")[:300]
        try:
            style, _ = bundle.style_for(str(body.get("voice") or bundle.spec))
            speed = float(body.get("speed") or bundle.speed)
        except (ValueError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        lang = _state(request).settings.kokoro_lang
        samples, rate = await asyncio.to_thread(bundle.kokoro.create, text, voice=style, speed=speed, lang=lang)
        return Response(_wav_bytes(samples, rate), media_type="audio/wav")

    @app.post("/api/sessions/{pc_id}/wake", dependencies=[Depends(_check_auth)])
    async def wake_session(pc_id: str, request: Request) -> dict[str, Any]:
        """Tap-to-talk: open the wake window as if the wake word had been heard."""
        session = _state(request).voice_sessions.get(pc_id)
        if session is None:
            raise HTTPException(status_code=404, detail="no such voice session")
        session.woke(time.monotonic())
        return {"ok": True, "pc_id": pc_id}

    @app.post("/api/announce", dependencies=[Depends(_check_auth)])
    async def announce(request: Request) -> dict[str, Any]:
        """Speak a sentence on every live session, unprompted (the orchestrator's reminders).

        The text goes straight to TTS: no LLM and no conversation context, so whatever
        is in it (an event title from a shared calendar, say) is only ever read aloud.
        Returns how many sessions it was queued on; 0 tells the caller nobody heard it.
        """
        from pipecat.frames.frames import TTSSpeakFrame

        from cybernet_voice.sentences import clean_for_speech

        state = _state(request)
        body = await request.json()
        text = clean_for_speech(str(body.get("text") or "")).strip()[:500]
        if not text:
            raise HTTPException(status_code=400, detail="text is required")
        spoken = 0
        for pc_id, worker in list(state.workers.items()):
            frame = TTSSpeakFrame(text=text, append_to_context=False)
            frame.interruptible = False  # background noise must not cut a reminder off
            try:
                await worker.queue_frame(frame)
                spoken += 1
            except Exception as exc:  # noqa: BLE001 - one dead session must not stop the others
                logger.warning(f"announce: session {pc_id} failed: {exc}")
        logger.info(f"announce: queued on {spoken} of {len(state.workers)} session(s)")
        return {"sessions": spoken}

    @app.patch("/api/offer", dependencies=[Depends(_check_auth)])
    async def ice_candidates(request: Request) -> dict[str, str]:
        """Trickle ICE candidates (Pipecat client PATCH /api/offer)."""
        from pipecat.transports.smallwebrtc.request_handler import (
            IceCandidate,
            SmallWebRTCPatchRequest,
        )

        body = await request.json()
        try:
            patch = SmallWebRTCPatchRequest(
                pc_id=body["pc_id"],
                candidates=[IceCandidate(**c) for c in body.get("candidates", [])],
            )
        except (KeyError, TypeError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid patch: {exc}") from exc
        await _webrtc_handler(_state(request)).handle_patch_request(patch)
        return {"status": "success"}

    return app


def main() -> None:
    import uvicorn

    settings = get_settings()
    logger.remove()
    logger.add(sys.stderr, level=settings.log_level.upper())
    uvicorn.run(
        create_app(settings),
        host=settings.voice_host,
        port=settings.voice_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
