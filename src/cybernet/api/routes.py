"""HTTP and WebSocket routes."""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass
from typing import Any

import httpx
from fastapi import (
	APIRouter,
	Depends,
	HTTPException,
	Request,
	Response,
	WebSocket,
	WebSocketDisconnect,
)
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field, ValidationError

from .. import spend
from ..agents.runner import Agents
from ..collectors.base import Collector
from ..config import GENERATED_SECRETS, SECRET_FIELDS, RuntimeConfig, new_token
from ..core import OWNER, App
from ..gateway import Gateway
from ..hive import BeeEvent, apply_event
from ..integrations.graph import GraphClient
from ..integrations.icloud import ICloudCalendar
from ..integrations.links import request_links
from ..integrations.obsidian import Vault as NoteVault
from ..snapshot import SnapshotHub, build, container_rows
from . import auth

WEB = __import__("pathlib").Path(__file__).resolve().parent.parent / "web"


@dataclass
class Services:
	app: App
	gateway: Gateway
	agents: Agents
	hub: SnapshotHub
	notes: NoteVault
	graph: GraphClient
	icloud: ICloudCalendar
	collectors: dict[str, Collector]


log = logging.getLogger(__name__)
router = APIRouter()


def svc(request: Request) -> Services:
	return request.app.state.services


def admin(request: Request) -> Services:
	s = svc(request)
	if not auth.is_admin(s.app, request):
		raise HTTPException(401, "Sign in required.")
	return s


# ---------------- pages ----------------


@functools.cache
def _asset_version() -> str:
	"""Hash of every static JS/CSS file, fixed for the life of the process.

	/static has no Cache-Control, so browsers (and the HUD's kiosk Chromium) keep
	serving old scripts after a deploy. Putting this in each script URL makes a new
	release load fresh files while unchanged ones still cache.
	"""
	h = hashlib.sha256()
	for f in sorted((WEB / "static").glob("*")):
		if f.suffix in (".js", ".css"):
			h.update(f.name.encode() + f.read_bytes())
	return h.hexdigest()[:12]


_STATIC_REF = re.compile(r'((?:src|href)="/static/[\w.-]+\.(?:js|css))"')


@functools.cache
def _page(name: str) -> str:
	html = (WEB / name).read_text(encoding="utf-8")
	return _STATIC_REF.sub(lambda m: f'{m.group(1)}?v={_asset_version()}"', html)


@router.get("/", include_in_schema=False)
async def hud_page() -> HTMLResponse:
	return HTMLResponse(_page("hud.html"), headers={"Cache-Control": "no-cache"})


@router.get("/config", include_in_schema=False)
async def config_page() -> HTMLResponse:
	return HTMLResponse(_page("config.html"), headers={"Cache-Control": "no-cache"})


@router.get("/favicon.ico", include_in_schema=False)
async def favicon() -> FileResponse:
	"""Browsers and iPads ask for /favicon.ico at the root regardless of the <link> tags."""
	return FileResponse(
		WEB / "static" / "favicon.ico", headers={"Cache-Control": "public, max-age=86400"}
	)


@router.get("/health")
async def health(request: Request) -> dict:
	s = svc(request)
	out: dict[str, Any] = {"ok": True, "demo": s.app.demo}
	# Source details include hostnames and error text: signed-in console only.
	if auth.is_admin(s.app, request):
		out["sources"] = s.hub.current().get("sources")
	return out


# ---------------- HUD ----------------


@router.websocket("/ws")
async def ws(websocket: WebSocket) -> None:
	s: Services = websocket.app.state.services
	if not auth.hud_ok_ws(s.app, websocket):
		await websocket.close(code=4401)
		return
	await websocket.accept()
	await s.hub.register(websocket)
	try:
		while True:
			msg = await websocket.receive_text()
			if msg == "ping":
				await websocket.send_text("pong")
	except WebSocketDisconnect:
		pass
	finally:
		s.hub.unregister(websocket)


@router.get("/api/snapshot")
async def snapshot(request: Request, key: str | None = None) -> dict:
	s = svc(request)
	if not auth.hud_ok(s.app, key) and not auth.is_admin(s.app, request):
		raise HTTPException(401, "HUD key required.")
	return build(s.app)


@router.get("/api/panel/graph")
async def panel_graph(request: Request, key: str | None = None) -> dict:
	"""Points for a graph panel the Chief put on the wall (last hour of its PromQL)."""
	s = svc(request)
	if not auth.hud_ok(s.app, key):
		raise HTTPException(401, "HUD key required.")
	panel = s.app.store.get("hud_panel") or {}
	if panel.get("kind") != "graph" or not panel.get("ref"):
		return {"points": []}
	end = time.time()
	if s.app.demo:
		import math

		return {"points": [[end - 3600 + i * 60, 40 + 15 * math.sin(i / 7)] for i in range(61)]}
	from ..collectors.prometheus import PrometheusClient

	client = PrometheusClient(s.app.config.prometheus.url)
	try:
		series = await client.query_range(panel["ref"], end - 3600, end, "60s")
	except Exception:  # noqa: BLE001 - an invalid query just shows an empty panel
		return {"points": []}
	finally:
		await client.close()
	values = series[0]["values"] if series else []
	return {"points": [[float(t), float(v)] for t, v in values]}


class StandDown(BaseModel):
	source: str = Field(default="hud", max_length=20)
	phrase: str = Field(default="", max_length=120)
	key: str | None = None


@router.post("/api/killswitch/stand-down")
async def stand_down(body: StandDown, request: Request) -> dict:
	"""Fail-safe: the HUD button, the voice service or an admin can stand down. Re-arm is admin only."""
	s = svc(request)
	allowed = (
		auth.hud_ok(s.app, body.key)
		or auth.service_ok(s.app, request, "voice_token")
		or auth.is_admin(s.app, request)
	)
	if not allowed:
		raise HTTPException(401, "HUD key required.")
	by = OWNER if auth.is_admin(s.app, request) else body.source
	state = s.gateway.stand_down(by, body.source, body.phrase)
	await s.hub.broadcast()
	return state


def _voice_auth(s: "Services") -> dict[str, str]:
	"""The voice service only accepts offers from us (REQUIRE_OFFER_AUTH)."""
	tok = s.app.secret("voice_token")
	return {"authorization": f"Bearer {tok}"} if tok else {}


@router.post("/voice/offer")
async def voice_offer(request: Request) -> Response:
	"""Proxy WebRTC signaling to the voice service so the HUD talks to one origin."""
	s = svc(request)
	if not auth.hud_ok(s.app, request.query_params.get("key")):
		raise HTTPException(401, "HUD key required.")
	if not s.app.config.voice.enabled:
		raise HTTPException(503, "Voice is disabled.")
	body = await request.body()
	async with httpx.AsyncClient(timeout=20) as http:
		r = await http.post(
			f"{s.app.voice_url}/api/offer",
			content=body,
			headers={
				"content-type": request.headers.get("content-type", "application/json"),
				**_voice_auth(s),
			},
		)
	return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


class VoiceWake(BaseModel):
	pc_id: str = Field(min_length=1, max_length=200)


@router.post("/voice/wake")
async def voice_wake(body: VoiceWake, request: Request) -> Response:
	"""Tap-to-talk from the HUD: wake that voice session as if the wake word was heard."""
	s = svc(request)
	if not auth.hud_ok(s.app, request.query_params.get("key")) or not s.app.config.voice.enabled:
		raise HTTPException(401, "Not allowed.")
	from urllib.parse import quote

	async with httpx.AsyncClient(timeout=10) as http:
		r = await http.post(
			f"{s.app.voice_url}/api/sessions/{quote(body.pc_id, safe='')}/wake",
			headers=_voice_auth(s),
		)
	return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


@router.patch("/voice/offer")
async def voice_ice(request: Request) -> Response:
	"""Trickle-ICE candidates (Pipecat SmallWebRTC uses PATCH on the offer endpoint)."""
	s = svc(request)
	if not auth.hud_ok(s.app, request.query_params.get("key")) or not s.app.config.voice.enabled:
		raise HTTPException(401, "Not allowed.")
	async with httpx.AsyncClient(timeout=20) as http:
		r = await http.patch(
			f"{s.app.voice_url}/api/offer",
			content=await request.body(),
			headers={"content-type": "application/json", **_voice_auth(s)},
		)
	return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


# ---------------- service endpoints ----------------


@router.post("/api/hive/events")
async def hive_events(request: Request) -> dict:
	s = svc(request)
	if not s.app.config.hive.enabled:
		raise HTTPException(503, "Hive push is disabled.")
	if not auth.service_ok(s.app, request, "hive_token"):
		raise HTTPException(401, "Bad hive token.")
	raw = await request.json()
	items = raw if isinstance(raw, list) else [raw]
	out = []
	for item in items[:50]:
		try:
			out.append(apply_event(s.app, BeeEvent.model_validate(item)))
		except (ValidationError, ValueError) as exc:
			raise HTTPException(422, str(exc)) from exc
	return {"accepted": out}


@router.post("/api/kuma/webhook")
async def kuma_webhook(request: Request) -> dict:
	"""Uptime Kuma's Webhook notification. The body is never trusted or stored: a valid
	token only makes us re-read Kuma's /metrics now (and re-run the health checks), so
	a monitor going down reaches the orb within seconds instead of the next poll."""
	s = svc(request)
	if not s.app.config.kuma.enabled:
		raise HTTPException(503, "Uptime Kuma is switched off in the console.")
	if not auth.service_ok(s.app, request, "kuma_webhook_token"):
		raise HTTPException(401, "Bad Kuma webhook token.")
	col = s.collectors.get("kuma")
	ok = bool(col) and await col.run_once()
	health = s.collectors.get("health")
	if ok and health is not None and health.enabled:
		await health.run_once()
	return {"refreshed": ok}


class Converse(BaseModel):
	text: str = Field(min_length=1, max_length=2000)
	session_id: str = Field(default_factory=lambda: uuid.uuid4().hex, max_length=64)
	source: str = Field(default="text", max_length=20)
	# The HUD's typed chat sends its HUD key (when one is required), like stand-down does.
	key: str | None = None


@router.post("/api/chief/converse")
async def converse(body: Converse, request: Request) -> StreamingResponse:
	"""SSE: data: {"delta": ...} ... then data: {"done": true, "reply": ...}."""
	s = svc(request)
	# The HUD may type to the assistant with the same access it has to the mic: anyone at the
	# wall can already talk to it, and every action still goes through the gateway.
	from_hud = body.source == "hud" and auth.hud_ok(s.app, body.key)
	if not (
		auth.service_ok(s.app, request, "voice_token") or auth.is_admin(s.app, request) or from_hud
	):
		raise HTTPException(401, "Voice token, HUD key or admin session required.")
	queue: asyncio.Queue[dict | None] = asyncio.Queue()

	async def sink(text: str) -> None:
		await queue.put({"delta": text})

	async def worker() -> None:
		try:
			reply = await s.agents.converse(body.session_id, body.text, sink, body.source)
			await queue.put({"done": True, "reply": reply})
		except Exception:  # noqa: BLE001 - surface as an SSE error event
			log.exception("converse failed")
			await queue.put({"error": "The assistant hit an error; see the server log."})
		finally:
			await queue.put(None)

	async def stream():
		task = asyncio.create_task(worker())
		try:
			while (item := await queue.get()) is not None:
				yield f"data: {json.dumps(item)}\n\n"
		finally:
			if not task.done():
				task.cancel()

	return StreamingResponse(
		stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
	)


@router.get("/api/voice/settings")
async def voice_settings(request: Request) -> dict:
	"""Read by the voice service at startup so the console's voice choice survives restarts."""
	s = svc(request)
	if not (auth.service_ok(s.app, request, "voice_token") or auth.is_admin(s.app, request)):
		raise HTTPException(401, "Voice token required.")
	return {"tts_voice": s.app.config.voice.tts_voice, "tts_speed": s.app.config.voice.tts_speed}


@router.get("/api/voice/voices")
async def voice_list(s: Services = Depends(admin)) -> dict:
	async with httpx.AsyncClient(timeout=10) as http:
		try:
			r = await http.get(f"{s.app.voice_url}/api/voices", headers=_voice_auth(s))
			r.raise_for_status()
			return {"reachable": True, **r.json()}
		except httpx.HTTPError as exc:
			return {"reachable": False, "error": f"{type(exc).__name__}: {exc}"}


class VoicePreview(BaseModel):
	voice: str = Field(min_length=1, max_length=200)
	speed: float = Field(default=1.0, ge=0.5, le=2.0)
	text: str = Field(default="", max_length=300)


@router.post("/api/voice/preview")
async def voice_preview(body: VoicePreview, s: Services = Depends(admin)) -> Response:
	async with httpx.AsyncClient(timeout=60) as http:
		try:
			r = await http.post(
				f"{s.app.voice_url}/api/tts/preview",
				headers=_voice_auth(s),
				json=body.model_dump(),
			)
		except httpx.HTTPError as exc:
			raise HTTPException(502, f"Voice service not reachable: {type(exc).__name__}") from exc
	return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


class VoiceMute(BaseModel):
	muted: bool
	key: str | None = None


@router.post("/api/voice/mute")
async def voice_mute(body: VoiceMute, request: Request) -> dict:
	"""Mic on/off. Allowed from the HUD (like stand-down) and the console/chat."""
	s = svc(request)
	if not (auth.hud_ok(s.app, body.key) or auth.is_admin(s.app, request)):
		raise HTTPException(401, "HUD key or sign-in required.")
	s.app.store.put("voice_muted", {"muted": body.muted, "ts": time.time()})
	s.app.store.audit(
		actor=OWNER if auth.is_admin(s.app, request) else "hud",
		action="mic_off" if body.muted else "mic_on",
		decision="executed",
		result="microphone muted" if body.muted else "microphone on",
	)
	await s.hub.broadcast()
	return {"muted": body.muted}


class VoiceState(BaseModel):
	state: str = Field(pattern="^(idle|listening|thinking|speaking)$")
	text: str | None = Field(default=None, max_length=2000)
	heard: str | None = Field(default=None, max_length=2000)


@router.post("/api/voice/state")
async def voice_state(body: VoiceState, request: Request) -> dict:
	s = svc(request)
	if not auth.service_ok(s.app, request, "voice_token"):
		raise HTTPException(401, "Bad voice token.")
	s.app.store.put("voice_state", {**body.model_dump(), "ts": time.time()})
	s.app.bus.publish("voice", state=body.state)
	return {"ok": True}


# ---------------- auth ----------------


class Password(BaseModel):
	password: str = Field(min_length=1, max_length=200)


class Setup(Password):
	# The one-time code the server logs at startup while no password is set.
	code: str = Field(default="", max_length=64)


class PasswordChange(BaseModel):
	current: str = Field(max_length=200)
	new: str = Field(max_length=200)


@router.get("/api/auth/status")
async def auth_status(request: Request) -> dict:
	s = svc(request)
	return {
		"setup_needed": not auth.has_password(s.app),
		"setup_code_needed": not auth.has_password(s.app),
		"signed_in": auth.is_admin(s.app, request),
		"demo": s.app.demo,
	}


def _set_cookie(resp: Response, s: Services, request: Request) -> None:
	resp.set_cookie(
		auth.COOKIE,
		auth.make_session(s.app),
		max_age=auth.SESSION_DAYS * 86400,
		httponly=True,
		samesite="strict",
		secure=request.url.scheme == "https",
	)


@router.post("/api/auth/setup")
async def auth_setup(body: Setup, request: Request, response: Response) -> dict:
	s = svc(request)
	if auth.has_password(s.app):
		raise HTTPException(409, "Already set up.")
	ip = client_ip(request)
	if auth.login_locked(ip):
		raise HTTPException(429, "Too many attempts. Try again later.")
	if not auth.setup_code_ok(body.code):
		auth.record_failure(ip)
		await auth.failed_login_delay()
		raise HTTPException(401, "Wrong setup code. It is printed in the server log.")
	auth.set_password(s.app, body.password, actor=OWNER, via=who(request), how="first setup")
	auth.clear_setup_code()
	_set_cookie(response, s, request)
	return {"ok": True}


@router.post("/api/auth/login")
async def auth_login(body: Password, request: Request, response: Response) -> dict:
	s = svc(request)
	ip = client_ip(request)
	if auth.login_locked(ip):
		raise HTTPException(429, "Too many failed sign-ins. Try again later.")
	if not await auth.check_password_async(s.app, body.password):
		auth.record_failure(ip)
		await auth.failed_login_delay()
		raise HTTPException(401, "Wrong password.")
	auth.clear_failures(ip)
	_set_cookie(response, s, request)
	return {"ok": True}


@router.post("/api/auth/logout")
async def auth_logout(request: Request, response: Response) -> dict:
	s = svc(request)
	# Cookies are stateless, so signing out rotates the signing secret: a copied cookie
	# stops working too. Only a signed-in caller can do that.
	if auth.is_admin(s.app, request):
		auth.end_sessions(s.app)
	response.delete_cookie(auth.COOKIE)
	return {"ok": True}


@router.post("/api/auth/password")
async def auth_password(
	body: PasswordChange, request: Request, response: Response, s: Services = Depends(admin)
) -> dict:
	if not await auth.check_password_async(s.app, body.current):
		await auth.failed_login_delay()
		raise HTTPException(401, "Current password is wrong.")
	auth.set_password(s.app, body.new, actor=OWNER, via=who(request))
	_set_cookie(response, s, request)
	return {"ok": True}


# ---------------- configuration ----------------


@router.get("/api/config")
async def get_config(s: Services = Depends(admin)) -> dict:
	return {
		"config": s.app.config.model_dump(mode="json"),
		"secrets": s.app.vault.status(),
		"schema": RuntimeConfig.model_json_schema(),
		"demo_forced": s.app.settings.demo,
		"anthropic_from_env": bool(s.app.settings.anthropic_api_key),
		"tests": current_tests(s),
	}


@router.put("/api/config/{section}")
async def put_config(
	section: str, body: dict[str, Any], request: Request, s: Services = Depends(admin)
) -> dict:
	before = s.app.config.model_dump(mode="json").get(section, {})
	try:
		cfg = s.app.configs.update_section(section, body, actor=OWNER, via=who(request))
	except KeyError as exc:
		raise HTTPException(404, f"No config section {section}.") from exc
	except ValidationError as exc:
		raise HTTPException(
			422, exc.errors()[0]["msg"] + f" ({'.'.join(map(str, exc.errors()[0]['loc']))})"
		) from exc
	s.app.store.audit(
		actor=OWNER,
		action="config_change",
		target=section,
		decision="executed",
		detail={"keys": sorted(body)},
	)
	s.app.bus.publish("config", section=section)
	after = cfg.model_dump(mode="json")[section]
	_clear_marks(s, {f"{section}.{k}" for k in after if after.get(k) != before.get(k)})
	out: dict[str, Any] = {"config": cfg.model_dump(mode="json")}
	if section == "weather" and "weather" in s.collectors:
		# Show the new place now rather than at the next 10-minute poll.
		await s.collectors["weather"].run_once()
		await s.hub.broadcast()
	if section == "voice" and cfg.voice.enabled:
		out["voice_push"] = await _push_voice(s)
	return out


async def _push_voice(s: "Services") -> str:
	"""Switch the running voice service to the saved voice. It also reads it at startup."""
	v = s.app.config.voice
	try:
		async with httpx.AsyncClient(timeout=10) as http:
			r = await http.put(
				f"{v.url.rstrip('/')}/api/tts/voice",
				headers=_voice_auth(s),
				json={"voice": v.tts_voice, "speed": v.tts_speed},
			)
		if r.status_code >= 400:
			return f"voice service refused: {r.text[:200]}"
		return "applied"
	except httpx.HTTPError as exc:
		return f"saved; voice service not reachable ({type(exc).__name__}), it will pick it up when it starts"


def _clear_marks(s: "Services", names: set[str]) -> None:
	"""A changed credential hasn't been tested yet: drop its old check mark."""
	saved = s.app.store.get("test_results", {})
	for result in saved.values():
		for name in names:
			result.get("fields", {}).pop(name, None)
	s.app.store.put("test_results", saved)


class SecretValue(BaseModel):
	value: str = Field(max_length=20000)


def _agent(ua: str) -> str:
	"""'Safari on macOS' from a User-Agent: enough to tell your devices apart."""
	browser = next(
		(
			name
			for key, name in (
				("Edg/", "Edge"),
				("Firefox/", "Firefox"),
				("Chrome/", "Chrome"),
				("Safari/", "Safari"),
				("curl/", "curl"),
				("python", "a script"),
			)
			if key in ua
		),
		"an unknown client",
	)
	osname = next(
		(
			name
			for key, name in (
				("iPhone", "iPhone"),
				("iPad", "iPad"),
				("Android", "Android"),
				("Mac OS X", "macOS"),
				("Windows", "Windows"),
				("Linux", "Linux"),
			)
			if key in ua
		),
		"",
	)
	return f"{browser} on {osname}" if osname else browser


def client_ip(request: Request) -> str:
	"""The caller's address. Uvicorn sets it from X-Forwarded-For only for trusted proxies
	(CYBERNET_FORWARDED_ALLOW_IPS), so the header can't be spoofed by other clients."""
	return request.client.host if request.client else "?"


def who(request: Request) -> str:
	"""Where a console change came from: client address and browser."""
	return f"{client_ip(request)}, {_agent(request.headers.get('user-agent', ''))}"


@router.put("/api/secrets/{name}")
async def put_secret(
	name: str, body: SecretValue, request: Request, s: Services = Depends(admin)
) -> dict:
	if name not in SECRET_FIELDS:
		raise HTTPException(404, "Unknown secret.")
	if not body.value.strip():
		raise HTTPException(400, "Type a value first. To remove a secret, use Clear.")
	s.app.vault.set(name, body.value.strip(), actor=OWNER, via=who(request))
	_clear_marks(s, {name})
	return {"secrets": s.app.vault.status()}


@router.delete("/api/secrets/{name}")
async def delete_secret(name: str, request: Request, s: Services = Depends(admin)) -> dict:
	if name not in SECRET_FIELDS:
		raise HTTPException(404, "Unknown secret.")
	s.app.vault.set(name, None, actor=OWNER, via=who(request))
	_clear_marks(s, {name})
	return {"secrets": s.app.vault.status()}


@router.post("/api/secrets/{name}/regenerate")
async def regenerate_secret(name: str, request: Request, s: Services = Depends(admin)) -> dict:
	if name not in GENERATED_SECRETS:
		raise HTTPException(400, "Only service tokens can be generated here.")
	s.app.vault.set(name, new_token(), actor=OWNER, via=who(request))
	return {"value": s.app.vault.get(name)}


@router.get("/api/secrets/{name}/reveal")
async def reveal_secret(name: str, s: Services = Depends(admin)) -> dict:
	"""Only the generated service tokens can be read back (you need them to configure clients)."""
	if name not in GENERATED_SECRETS:
		raise HTTPException(403, "This secret is write-only.")
	return {"value": s.app.vault.get(name)}


# ---------------- tests ----------------


# Which credential fields each test vouches for (secret names, or section.field for usernames).
TEST_FIELDS: dict[str, list[str]] = {
	"portainer": ["portainer_read_token"],
	"gitea": ["gitea_read_token"],
	"kea": ["kea.username", "kea_password"],
	"anthropic": ["anthropic_api_key"],
	"obsidian": ["obsidian.git_username", "obsidian_token"],
	"jellyfin": ["jellyfin_api_key"],
	"prowlarr": ["prowlarr_api_key"],
	"kuma": ["kuma_api_key"],
	"icloud": ["icloud.username", "icloud_app_password"],
	"research": ["serper_api_key"],
	"news": ["gnews_api_key"],
	"reolink": ["reolink.username", "reolink_password"],
}


@router.post("/api/test/{target}")
async def test_target(target: str, s: Services = Depends(admin)) -> dict:
	try:
		return await run_test(s, target)
	except KeyError as exc:
		raise HTTPException(404, f"Nothing to test called {target}.") from exc


@router.get("/api/tests")
async def test_results(s: Services = Depends(admin)) -> dict:
	return {"tests": current_tests(s)}


def current_tests(s: "Services") -> dict:
	"""Saved test results, with the NVR marks refreshed from the live collector's
	login (every poll) when that's newer than the last manual Test."""
	tests = dict(s.app.store.get("test_results", {}))
	col = s.collectors.get("reolink")
	login = getattr(col, "login", None) if col is not None and col.enabled else None
	if login and login["ts"] > (tests.get("reolink") or {}).get("ts", 0):
		fields = {
			name: {"ok": login["ok"], "error": login["error"]}
			for name in TEST_FIELDS["reolink"]
			if _field_is_set(s, name)
		}
		tests["reolink"] = {**(tests.get("reolink") or {}), "ts": login["ts"], "fields": fields}
	return tests


# Checked in the background; anthropic is left out because each test is a (tiny) paid call.
AUTO_TEST_TARGETS = (
	"portainer",
	"gitea",
	"kea",
	"devices",
	"media",
	"jellyfin",
	"prowlarr",
	"kuma",
	"voice",
	"icloud",
)


def auto_testable(s: "Services", target: str) -> bool:
	cfg = s.app.config
	return {
		"portainer": cfg.portainer.enabled and bool(s.app.secret("portainer_read_token")),
		"gitea": cfg.gitea.enabled
		and bool(s.app.secret("gitea_read_token") or s.app.secret("gitea_write_token")),
		"kea": cfg.kea.enabled and bool(cfg.kea.username),
		"devices": cfg.devices.enabled
		and (cfg.devices.left.kind != "off" or cfg.devices.right.kind != "off"),
		"media": cfg.media.enabled
		and bool(s.app.secret("sonarr_api_key") or s.app.secret("radarr_api_key")),
		"voice": cfg.voice.enabled,
		"jellyfin": cfg.jellyfin.enabled and bool(s.app.secret("jellyfin_api_key")),
		"prowlarr": cfg.prowlarr.enabled and bool(s.app.secret("prowlarr_api_key")),
		"kuma": cfg.kuma.enabled and bool(s.app.secret("kuma_api_key")),
		"icloud": s.icloud.configured,
	}.get(target, False)


async def credential_check_loop(s: "Services", every_seconds: int = 1800) -> None:
	"""Keep the console's ✓/✗ marks current without anyone pressing Save & Test."""
	import asyncio

	await asyncio.sleep(20)
	while True:
		if not s.app.demo:
			for target in AUTO_TEST_TARGETS:
				if auto_testable(s, target):
					try:
						await run_test(s, target)
					except Exception:  # noqa: BLE001 - a check that crashes just leaves the old mark
						logging.getLogger(__name__).exception("credential check %s failed", target)
		await asyncio.sleep(every_seconds)


async def run_test(s: "Services", target: str) -> dict:
	started = time.time()
	ok, summary, error, data = True, None, None, None
	try:
		if target == "reolink":
			# Manual only (not in AUTO_TEST_TARGETS): a fresh NVR login plus one snapshot.
			from ..overnight import diagnose

			# Poll now, so the Collector check reports this poll, not whether the
			# 60-second loop happened to run yet. run_once records its own errors.
			col = s.collectors.get("reolink")
			if col is not None and col.enabled and not s.app.demo:
				with contextlib.suppress(TimeoutError):
					await asyncio.wait_for(col.run_once(), diagnose.LOGIN_TIMEOUT + 10)
			checks = await diagnose.run_checks(s.app)
			data = diagnose.as_dicts(checks)
			summary = [f"{c['mark']} {c['name']}: {c['detail']}" for c in data]
			if diagnose.failed(checks):
				raise RuntimeError(diagnose.summary(checks))
		elif target in s.collectors and target != "demo":
			data = await s.collectors[target].collect()
			summary = _summarize(target, data)
			if target == "media":
				from ..collectors.media import media_issues

				found = media_issues(data, s.app.config.media)
				summary["download_issues"] = [i["message"] for i in found.values()] or "none"
		elif target == "anthropic":
			client = s.agents.llm.client()
			r = await client.messages.create(
				model=s.app.config.agents.triage_model,
				max_tokens=16,
				output_config={"effort": "low"},
				messages=[{"role": "user", "content": "Reply with the word ready."}],
			)
			s.agents.llm._record("test", r.model, r.usage)
			summary = (
				"".join(b.text for b in r.content if b.type == "text").strip() or r.stop_reason
			)
		elif target == "icloud":
			data = await s.icloud.test()
			summary = (
				f"{len(data['calendars'])} calendars, {data['events_today']} events today: "
				+ ", ".join(data["calendars"])
			)
		elif target == "presence":
			# Not in AUTO_TEST_TARGETS on purpose: each run knocks on and pings the phone.
			from ..collectors.kea import check_presence

			data = await check_presence(s.app)
			if data["state"] is None:
				raise RuntimeError(data["reason"])
			summary = f"{data['state'].upper()}: " + "; ".join(
				f"{d['mac']} at {d.get('ip') or 'no lease'}, ping "
				+ {True: "answered", False: "silent", None: "not sent"}[d.get("ping")]
				+ (
					f", lease renewed {d['seen_s'] // 60} min ago"
					if d.get("seen_s") is not None
					else ""
				)
				for d in data["devices"]
			)
		elif target == "research":
			# Manual only (not in AUTO_TEST_TARGETS): each test spends one Serper credit.
			from ..integrations import serper

			r = s.app.config.research
			key = s.app.secret("serper_api_key")
			parts = []
			if key:
				res = await serper.search(key, "weather today", num=1)
				if not res.get("results") and not res.get("answer_box"):
					raise RuntimeError("Serper answered, but with no results")
				parts.append("Serper OK" + ("" if r.serper_enabled else " (switched off)"))
			elif r.serper_enabled:
				raise RuntimeError("Serper is on but its API key isn't set")
			parts.append("Anthropic search " + ("ON" if r.anthropic_search else "off"))
			if not key and not r.anthropic_search:
				raise RuntimeError("No web search: add a Serper key or switch on Anthropic search")
			summary = "; ".join(parts)
		elif target == "news":
			# Manual only: a GNews test uses one of the free plan's 100 daily requests.
			from ..integrations import gnews, news

			cfg = s.app.config.news
			parts = []
			ep = await news.latest_episode(cfg.podcast_feed) if cfg.podcast_feed else None
			parts.append(f"podcast: {ep['show']} ({ep['title']})" if ep else "podcast: none")
			key = s.app.secret("gnews_api_key")
			if key:
				got = await gnews.news(key, limit=1, use_cache=False)
				parts.append(f"GNews OK ({len(got['articles'])} headline)")
			summary = "; ".join(parts)
		elif target == "voice":
			async with httpx.AsyncClient(timeout=8) as http:
				r = await http.get(f"{s.app.voice_url}/health", headers=_voice_auth(s))
				r.raise_for_status()
				summary = r.json()
		elif target == "obsidian":
			await s.notes.ensure()
			summary = await s.notes.status()
			if not s.app.config.obsidian.enabled:
				# Reachable is not working: agents skip a vault that is turned off.
				raise RuntimeError(
					"The vault is reachable, but the integration is turned off. Turn on Enabled, then Save & Test."
				)
		else:
			raise KeyError(target)
	except KeyError:
		raise
	except Exception as exc:  # noqa: BLE001 - the UI shows the error text
		ok, error = False, f"{type(exc).__name__}: {exc}"

	fields: dict[str, dict[str, Any]] = {}
	for name in TEST_FIELDS.get(target, []):
		if _field_is_set(s, name):
			fields[name] = {"ok": ok, "error": error}
	fields.update(await _extra_credential_checks(s, target))
	fields.update(_per_part_marks(s, target, data, error))
	if target == "reolink" and data:
		# User and password are right or wrong according to the Login check alone:
		# a stalled poll or a full disk says nothing about the credentials.
		fields = _reolink_marks(s, data)

	result = {"ok": ok, "ts": time.time(), "error": error, "fields": fields}
	saved = s.app.store.get("test_results", {})
	saved[target] = result
	s.app.store.put("test_results", saved)
	out = {"ok": ok, "fields": fields, "ms": int((time.time() - started) * 1000)}
	if target == "reolink" and data:
		out["checks"] = data  # every check, pass or fail, for the console's list
	if ok:
		out["summary"] = summary
	else:
		out["error"] = error
	return out


def _reolink_marks(s: "Services", checks: list[dict]) -> dict[str, dict[str, Any]]:
	by = {c["name"]: c for c in checks}
	login, pw = by.get("Login"), by.get("NVR password")
	marks: dict[str, dict[str, Any]] = {}
	# Only a login the NVR accepted or rejected says anything about the credentials;
	# a timeout or unreachable NVR leaves the marks as they were.
	cred = (login.get("cred") if login else None) or (True if login and login["ok"] else None)
	if cred is not None:
		for name in TEST_FIELDS["reolink"]:
			if _field_is_set(s, name):
				marks[name] = {"ok": cred, "error": None if cred else login["detail"]}
	if pw and pw["ok"] is False:
		marks["reolink_password"] = {"ok": False, "error": pw["detail"]}
	return marks


def _field_is_set(s: "Services", name: str) -> bool:
	if "." in name:
		section, key = name.split(".", 1)
		return bool(getattr(getattr(s.app.config, section), key, ""))
	return bool(s.app.secret(name))


def _per_part_marks(
	s: "Services", target: str, data: Any, error: str | None
) -> dict[str, dict[str, Any]]:
	"""Tests that cover two things at once (two devices, two apps) mark each one separately."""
	out: dict[str, dict[str, Any]] = {}
	if target == "devices":
		for side in ("left", "right"):
			dev = getattr(s.app.config.devices, side)
			part = (data or {}).get(side) or {"ok": False, "error": error}
			if dev.kind == "proxmox" and s.app.secret("proxmox_token_secret"):
				out["proxmox_token_secret"] = {
					"ok": bool(part.get("ok")),
					"error": part.get("error"),
				}
				out[
					"devices.left.proxmox_token_id"
					if side == "left"
					else "devices.right.proxmox_token_id"
				] = out["proxmox_token_secret"]
			if dev.kind != "off":
				out[f"devices.{side}.url"] = {
					"ok": bool(part.get("ok")),
					"error": part.get("error"),
				}
	elif target == "media":
		for kind, secret in (("tv", "sonarr_api_key"), ("movie", "radarr_api_key")):
			if not s.app.secret(secret):
				continue
			part = (data or {}).get(kind) or {"error": error or "no data"}
			out[secret] = {"ok": not part.get("error"), "error": part.get("error")}
		if s.app.config.media.nzbget_enabled and s.app.secret("nzbget_password"):
			part = (data or {}).get("nzbget") or {"error": error or "no data"}
			out["nzbget_password"] = {"ok": not part.get("error"), "error": part.get("error")}
	return out


async def _extra_credential_checks(s: "Services", target: str) -> dict[str, dict[str, Any]]:
	"""Credentials the main test doesn't exercise, checked with read-only calls."""
	out: dict[str, dict[str, Any]] = {}

	async def check(name: str, fn) -> None:
		if not s.app.secret(name):
			return
		try:
			problem = await fn()
			out[name] = {"ok": problem is None, "error": problem}
		except Exception as exc:  # noqa: BLE001 - reported next to the field
			out[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

	if target == "portainer":
		cfg = s.app.config.portainer

		async def portainer_write():
			async with httpx.AsyncClient(timeout=10, verify=cfg.verify_tls) as http:
				r = await http.get(
					f"{cfg.url.rstrip('/')}/api/users/me",
					headers={"X-API-Key": s.app.secret("portainer_write_token")},
				)
			return (
				None
				if r.status_code == 200
				else f"Portainer rejected the write token (HTTP {r.status_code})"
			)

		await check("portainer_write_token", portainer_write)
	elif target == "gitea":
		cfg = s.app.config.gitea

		async def gitea_write():
			async with httpx.AsyncClient(timeout=10) as http:
				for repo in cfg.repos:
					r = await http.get(
						f"{cfg.url.rstrip('/')}/api/v1/repos/{repo}",
						headers={"Authorization": f"token {s.app.secret('gitea_write_token')}"},
					)
					if r.status_code != 200:
						return f"{repo}: HTTP {r.status_code}"
					if not (r.json().get("permissions") or {}).get("push"):
						return f"{repo}: this token's account cannot push (merge) there"
			return None

		await check("gitea_write_token", gitea_write)
	elif target == "voice":

		async def voice_token():
			async with httpx.AsyncClient(timeout=8) as http:
				r = await http.get(f"{s.app.voice_url}/api/voices", headers=_voice_auth(s))
			if r.status_code in (401, 403):
				return "the voice service rejected this token (VOICE_SERVICE_TOKEN differs)"
			return None if r.status_code < 400 or r.status_code == 503 else f"HTTP {r.status_code}"

		await check("voice_token", voice_token)
	return out


def _summarize(target: str, data: Any) -> Any:
	if target == "devices":
		return {
			side: {k: v for k, v in (data.get(side) or {}).items() if k != "guests"}
			for side in ("left", "right")
		}
	if target == "media":

		def part(k: str, v: dict) -> dict:
			if v.get("error"):
				return v
			if k == "nzbget":
				return {x: v.get(x) for x in ("paused", "queue", "free_gb", "rate_kbs")}
			return {
				"library": v.get("library"),
				"missing": v.get("missing"),
				"downloading": v.get("queue_total"),
			}

		return {k: part(k, v) for k, v in data.items()}
	if target == "portainer":
		return {
			"environments": data["environments"],
			"stacks": [(x["name"], x["state"]) for x in data["stacks"]],
			"services": data["services"],
		}
	if target == "kuma":
		return {
			"monitors": data["total"],
			**data["counts"],
			"not_up": [(m["name"], m["status"]) for m in data["monitors"] if m["status"] != "up"],
		}
	if target == "prowlarr":
		return {
			"version": data["version"],
			"indexers": f"{data['counts']['ok']} of {data['counts']['enabled']} healthy",
			"problems": [(i["name"], i["state"]) for i in data["indexers"] if i["state"] != "ok"],
			"apps": [a["name"] for a in data["apps"]],
		}
	if target == "gitea":
		return {
			"renovate": data["renovate"],
			"prs": [(p["repo"], p["number"], p.get("bump"), p.get("ci")) for p in data["prs"]],
		}
	return data


@router.get("/api/sources")
async def sources(s: Services = Depends(admin)) -> dict:
	return {"health": s.hub.current().get("sources"), "raw": s.app.store.sources()}


# ---------------- gateway ----------------


@router.post("/api/killswitch/rearm")
async def rearm(s: Services = Depends(admin)) -> dict:
	state = s.gateway.rearm(OWNER)
	await s.hub.broadcast()
	return state


@router.get("/api/audit")
async def audit(limit: int = 200, action: str | None = None, s: Services = Depends(admin)) -> dict:
	return {"rows": s.app.store.audit_rows(limit=min(limit, 1000), action=action)}


PROPOSAL_MAX_AGE_DAYS = 7  # older proposals describe a situation that has moved on


@router.get("/api/proposals")
async def open_proposals(s: Services = Depends(admin)) -> dict:
	"""Proposals still waiting on the owner, for the Action Needed page.

	A proposal's own row stays 'proposed' after it runs, so the audit page kept
	offering Execute on ones already done. Executing logs a row with trigger
	'proposal:<id>'; any such row means it's been acted on."""
	since = time.time() - PROPOSAL_MAX_AGE_DAYS * 86400
	rows = s.app.store.query(
		"SELECT * FROM audit a WHERE a.decision = 'proposed' AND a.ts >= ? AND NOT EXISTS "
		"(SELECT 1 FROM audit b WHERE b.trigger = 'proposal:' || a.id) ORDER BY a.id DESC",
		(since,),
	)
	return {"rows": rows}


@router.post("/api/audit/{audit_id}/execute")
async def execute_proposal(audit_id: int, s: Services = Depends(admin)) -> dict:
	"""Approve a proposal logged in propose mode: re-run it through the gateway as the owner."""
	row = s.app.store.one("SELECT * FROM audit WHERE id = ?", (audit_id,))
	if not row or row["decision"] != "proposed":
		raise HTTPException(404, "No such proposal.")
	if s.app.store.one("SELECT id FROM audit WHERE trigger = ?", (f"proposal:{audit_id}",)):
		raise HTTPException(409, "That proposal was already executed.")
	params = json.loads(row["detail"]) if row["detail"] else {}
	res = await s.gateway.call(
		OWNER,
		row["action"],
		params,
		reason=f"approved proposal #{audit_id}",
		trigger=f"proposal:{audit_id}",
	)
	return res.as_dict()


@router.post("/api/renovate/run")
async def renovate_run(s: Services = Depends(admin)) -> dict:
	"""The console's Run Renovate now button: the same gateway action Friday uses, as the owner."""
	res = await s.gateway.call(OWNER, "run_renovate", {}, reason="console button")
	return res.as_dict()


@router.post("/api/prowlarr/test-indexers")
async def prowlarr_test_indexers(s: Services = Depends(admin)) -> dict:
	"""The console's Test all indexers button: the same gateway action Friday uses, as the owner."""
	res = await s.gateway.call(OWNER, "test_indexers", {}, reason="console button")
	if res.status == "executed" and "prowlarr" in s.collectors:
		await s.collectors["prowlarr"].run_once()  # show the new state without waiting
		await s.hub.broadcast()
	return res.as_dict()


@router.get("/api/requests")
async def list_requests(status: str | None = "pending", s: Services = Depends(admin)) -> dict:
	rows = s.app.store.requests(status=None if status == "all" else status, limit=200)
	# Resolved here from config, so the console only ever links to the configured apps.
	for r in rows:
		r["links"] = [{"label": lbl, "url": u} for lbl, u in request_links(s.app, r)]
	return {"rows": rows}


@router.post("/api/requests/{rid}/approve")
async def approve(rid: int, s: Services = Depends(admin)) -> dict:
	res = await s.gateway.approve_request(rid, OWNER)
	return res.as_dict()


@router.get("/api/maintenance")
async def maintenance_list(s: Services = Depends(admin)) -> dict:
	from .. import maintenance

	return {"tasks": maintenance.status(s.app)}


@router.post("/api/maintenance/{task}/done")
async def maintenance_done(task: str, s: Services = Depends(admin)) -> dict:
	res = await s.gateway.call(OWNER, "maintenance_done", {"task": task}, reason="console")
	return res.as_dict()


@router.post("/api/requests/{rid}/deny")
async def deny(rid: int, s: Services = Depends(admin)) -> dict:
	s.gateway.deny_request(rid, OWNER)
	return {"ok": True}


class AlertAck(BaseModel):
	id: str = Field(max_length=300)


@router.post("/api/alerts/ack")
async def alert_ack(body: AlertAck, s: Services = Depends(admin)) -> dict:
	"""Quiet one live alert until it clears (alertacks). Only ids on the Alerts card."""
	from .. import alertacks
	from ..snapshot import active_alerts

	row = next((a for a in active_alerts(s.app) if a["id"] == body.id), None)
	if not row:
		raise HTTPException(404, "That alert isn't open any more.")
	alertacks.acknowledge(s.app, body.id, row["message"])
	return {"ok": True}


@router.post("/api/alerts/unack")
async def alert_unack(body: AlertAck, s: Services = Depends(admin)) -> dict:
	from .. import alertacks

	return {"ok": alertacks.unacknowledge(s.app, body.id)}


@router.get("/api/spend")
async def spend_view(day: str | None = None, s: Services = Depends(admin)) -> dict:
	d = day or spend.today(s.app)
	days = s.app.store.query(
		"SELECT day, SUM(usd) AS usd, COUNT(*) AS calls FROM spend GROUP BY day "
		"ORDER BY day DESC LIMIT 14"
	)
	return {
		"day": d,
		"total": s.app.store.spend_for_day(d),
		"budget": spend.effective_budget(s.app, d),
		"base_budget": s.app.config.agents.daily_budget_usd,
		"refills": spend.refills(s.app, d),
		"breakdown": s.app.store.spend_breakdown(d),
		"days": days,
		# Trend context for the console card: the cap is daily, these are just for watching.
		"yesterday": s.app.store.spend_for_day(spend.yesterday(s.app)),
		"month": spend.spent_month(s.app),
		"month_start": spend.month_start(s.app),
	}


# ---------------- agents, brief, bees ----------------


class RunAgent(BaseModel):
	role: str = Field(pattern="^(chief|ops|updates|scribe|researcher)$")
	task: str = Field(min_length=1, max_length=2000)


@router.post("/api/agents/run")
async def run_agent(body: RunAgent, s: Services = Depends(admin)) -> dict:
	text = await s.agents.run_role(body.role, body.task, "manual:ui")
	return {"reply": text}


@router.get("/api/agents/status")
async def agents_status(s: Services = Depends(admin)) -> dict:
	return {
		"blocked": s.agents.can_act(),
		"llm": s.agents.llm.available,
		"sessions": len(s.agents.sessions),
		"killswitch": s.gateway.kill_state(),
	}


@router.post("/api/brief/regenerate")
async def regenerate_brief(s: Services = Depends(admin)) -> dict:
	return await s.agents.make_brief()


@router.get("/api/bees")
async def bees(s: Services = Depends(admin)) -> dict:
	return {
		"rows": s.app.store.query(
			"SELECT id, state, task, pct, updated, raw FROM bees ORDER BY updated DESC"
		)
	}


@router.post("/api/bees/clear")
async def clear_bees(s: Services = Depends(admin)) -> dict:
	n = s.app.store.execute("DELETE FROM bees WHERE state IN ('REAPED')").rowcount
	return {"removed": n}


# ---------------- integrations ----------------


@router.get("/api/weather/geocode")
async def weather_geocode(q: str, s: Services = Depends(admin)) -> dict:
	from ..collectors.weather import geocode

	if len(q.strip()) < 2:
		return {"results": []}
	try:
		return {"results": await geocode(q.strip())}
	except httpx.HTTPError as exc:
		raise HTTPException(502, f"Place lookup failed: {type(exc).__name__}") from exc


@router.get("/api/containers")
async def containers(s: Services = Depends(admin)) -> dict:
	"""Every container with figures (Prometheus, else Portainer), for the containers picker.
	With no figures at all, Portainer's container list still lets you pick."""
	rows, _ = container_rows(s.app)
	if not rows:
		data = (s.app.store.source("portainer") or {}).get("data") or {}
		rows = [
			{"name": c["name"], "host": st.get("environment") or ""}
			for st in data.get("stacks") or []
			for c in st.get("containers") or []
		]
	known = sorted({f"{c['name']}@{c['host']}" for c in rows})
	return {
		"containers": [{"key": k, "name": k.split("@")[0], "host": k.split("@")[1]} for k in known],
		"selected": s.app.config.hud.containers_selected,
	}


@router.get("/api/jellyfin/image/{item_id}")
async def jellyfin_image(item_id: str, request: Request, key: str | None = None) -> Response:
	"""Artwork for the HUD's Now playing panel, fetched with the server's key (and over
	HTTPS once the HUD is behind NPM, so the browser never mixes in plain-HTTP images)."""
	s = svc(request)
	if not auth.hud_ok(s.app, key) or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", item_id):
		raise HTTPException(404)
	from ..collectors.jellyfin import JellyfinClient

	api_key = s.app.secret("jellyfin_api_key")
	if not api_key:
		raise HTTPException(404)
	client = JellyfinClient(s.app.config.jellyfin.url, api_key)
	try:
		r = await client.image(item_id)
	finally:
		await client.close()
	if r.status_code != 200:
		raise HTTPException(404)
	return Response(
		r.content,
		media_type=r.headers.get("content-type", "image/jpeg"),
		headers={"Cache-Control": "max-age=86400"},
	)


@router.get("/api/graph/status")
async def graph_status(s: Services = Depends(admin)) -> dict:
	return {"accounts": s.graph.status(), "enabled": s.app.config.graph.enabled}


class GraphConnect(BaseModel):
	# The console's own origin (location.origin): Microsoft returns the browser there.
	origin: str = ""


GRAPH_CALLBACK = "/api/graph/callback"


@router.post("/api/graph/{label}/connect")
async def graph_connect(
	label: str, body: GraphConnect | None = None, s: Services = Depends(admin)
) -> dict:
	try:
		acct = s.graph._account_cfg(label)
		if acct.sign_in == "browser":
			origin = (body.origin if body else "").rstrip("/")
			if not re.fullmatch(r"https?://[A-Za-z0-9.\-]+(:\d+)?", origin):
				raise RuntimeError("The console did not send its address; reload the page.")
			return s.graph.start_browser_flow(label, origin + GRAPH_CALLBACK)
		return s.graph.start_device_flow(label)
	except (KeyError, RuntimeError) as exc:
		raise HTTPException(400, str(exc)) from exc


@router.get(GRAPH_CALLBACK, include_in_schema=False)
async def graph_callback(request: Request) -> HTMLResponse:
	"""Where Microsoft returns the browser after a browser sign-in.

	No console session is needed here: the single-use state value identifies the sign-in
	and the PKCE verifier stays on the server. The page then sends the browser back to the
	console with a same-site navigation, so the session cookie (SameSite=Strict) is sent.
	"""
	s = svc(request)
	label, state = await s.graph.finish_browser_flow(dict(request.query_params))
	ok = state.get("status") == "connected"
	title = "Connected" if ok else "Sign-in failed"
	detail = (
		f"{label} is connected as {state.get('username', '')}."
		if ok
		else state.get("error", "Sign-in failed.")
	)
	from html import escape

	body = (
		"<!doctype html><meta charset=utf-8><title>Cybernet: " + title + "</title>"
		"<body style='font-family:system-ui;background:#06121c;color:#e2f5ff;padding:40px'>"
		f"<h2>{escape(title)}</h2><p>{escape(detail)}</p>"
		"<p><a style='color:#5fd4ff' href='/config#integrations'>Back to the console</a></p>"
		"<script>setTimeout(function(){location.replace('/config#integrations')},"
		+ ("1500" if ok else "8000")
		+ ")</script></body>"
	)
	return HTMLResponse(
		body, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
	)


@router.post("/api/graph/{label}/disconnect")
async def graph_disconnect(label: str, s: Services = Depends(admin)) -> dict:
	s.graph.disconnect(label)
	return {"ok": True}


@router.post("/api/graph/test-report")
async def graph_test_report(s: Services = Depends(admin)) -> dict:
	"""Send a sample report through the real gateway path (rules, audit, Graph)."""
	name = s.app.config.general.assistant_name
	body = (
		f"This is a test report from {name}.\n\n"
		"## What this checks\n"
		"- the report account is signed in with **Mail.Send**\n"
		"- the gateway's `email_report` rules and audit\n"
		"- Markdown rendering in your mail client\n"
	)
	res = await s.gateway.call(
		OWNER,
		"email_report",
		{"title": "Test report", "body": body, "kind": "daily"},
		reason="console button",
	)
	return res.as_dict()


@router.get("/api/obsidian/status")
async def obsidian_status(s: Services = Depends(admin)) -> dict:
	return {
		"enabled": s.app.config.obsidian.enabled,
		**(await s.notes.status()),
		"demo_notes": s.app.store.get("demo_notes", [])[-5:],
	}


@router.post("/api/obsidian/sync")
async def obsidian_sync(s: Services = Depends(admin)) -> dict:
	await s.notes.ensure()
	return await s.notes.status()
